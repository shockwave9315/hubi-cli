"""Codex goes on by itself after a usage limit: no checkpoint names, no screen reading.

Codex (0.178–0.181) only stops at a limit and waits for its owner, but it writes
that stop into its conversation file: a task_complete event whose error is
usage_limit_exceeded. A user timer runs `hubi codex-resume tick` every minute:

1. In every running Codex of Hubi, is the last turn event such a stop?
2. If so, ask Codex for the real limits, at most every five minutes.
3. Once they are back, send it one "continue" message.

Whoever starts the Codex sooner ends the matter: a newer turn follows the stop.
A stop from before this was switched on is left alone. server_overloaded
("model at capacity") is retried the same way after five minutes.

Every stop gets one message, noted before it is sent: a crash in between loses
a message rather than sending two. The message goes only into an empty input
field (see input_empty): a draft would be sent half-written, and in a dialog
Enter would choose for the owner. Three resumes of one conversation in two
hours without lasting success slow down to one per half hour, and the owner is
told once (ntfy, when set up).
"""
import contextlib
import fcntl
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import time

from . import notify
from .core.model import HubiError, State, Unavailable
from .services import NotReady
from .storage import atomic_json, private_json

UNIT = "hubi6-codex-resume"
LIMIT, CAPACITY = "limit", "capacity"
REASONS = {"usage_limit_exceeded": LIMIT, "server_overloaded": CAPACITY}
TAIL = 2 << 20                  # a stop is followed by next to nothing; more means a turn is running
PROBE_EVERY = 300
CAPACITY_WAIT = 300
QUIET = 60                      # the owner is typing in that Codex: do not paste into their text
MIN_FIVE, MIN_WEEK = 10, 2      # percent left before it is worth going on
MANY, MANY_WINDOW, SLOW = 3, 7200, 1800
STUCK = 180                     # message sent, yet no new turn
FORGET = 8*86400
TEXT = {
    LIMIT: "Limit Codexa jest już odnowiony (wiadomość automatyczna od Hubi). Kontynuuj pracę od miejsca, w którym została przerwana.",
    CAPACITY: "Poprzednia tura przerwała się, bo model był przeciążony (wiadomość automatyczna od Hubi). Kontynuuj pracę od miejsca, w którym została przerwana.",
}


def path(c):
    return c.state_base/"codex-resume.json"


def read_state(c):
    try:
        state = private_json(path(c))
    except (OSError, ValueError, HubiError):
        state = {}
    return state if isinstance(state, dict) else {}


def last_turn_event(file):
    """The conversation's last turn event (its payload), None when its tail has none."""
    try:
        with open(file, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size-TAIL))
            lines = f.read().split(b"\n")
    except OSError:
        return None
    for line in reversed(lines):
        if b'"task_' not in line and b'"turn_aborted"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue                                    # cut at the start of the tail, or being written
        payload = event.get("payload") if isinstance(event, dict) and event.get("type") == "event_msg" else None
        if not isinstance(payload, dict) or payload.get("type") not in ("task_started", "task_complete", "turn_aborted"):
            continue
        return payload
    return None


def turn_start(file):
    """Where the turn that runs now begins in the file, or the file's end when none runs."""
    end = os.stat(file).st_size
    with open(file, "rb") as f:
        place = f.seek(max(0, end-TAIL))
        start = end
        for line in f:
            if b'"task_' in line or b'"turn_aborted"' in line:
                try:
                    event = json.loads(line)
                    kind = event["payload"].get("type") if event.get("type") == "event_msg" else None
                except (ValueError, KeyError, TypeError, AttributeError):
                    kind = None
                if kind in ("task_started", "task_complete", "turn_aborted"):
                    start = place if kind == "task_started" else end
            place += len(line)
    return start


def last_stop(file):
    """{turn, kind, at} when the conversation's last turn event is a stop we can undo, else None."""
    payload = last_turn_event(file) or {}
    error = payload.get("error") if payload.get("type") == "task_complete" else None
    info = error.get("codex_error_info") if isinstance(error, dict) else None
    kind = REASONS.get(info) if isinstance(info, str) else None
    turn, at = payload.get("turn_id"), payload.get("completed_at")
    if not kind or not isinstance(turn, str) or type(at) not in (int, float):
        return None
    return {"turn": turn, "kind": kind, "at": at}


SGR = re.compile(r"\x1b\[([0-9;:]*)m")


def styled(screen):
    """The screen as lines of (character, bold, dim); tmux carries a style over line ends."""
    lines, bold, dim = [], False, False
    for raw in screen.split("\n"):
        line, at = [], 0
        for m in [*SGR.finditer(raw), None]:
            line += [(ch, bold, dim) for ch in raw[at:m.start() if m else len(raw)]]
            if not m:
                break
            at = m.end()
            codes = re.split("[;:]", m[1])
            while codes:
                code = codes.pop(0)
                if code in ("38", "48", "58"):          # a colour: its numbers are no styles
                    del codes[:2 if codes[:1] == ["5"] else 4]
                elif code in ("", "0", "22"):
                    bold = dim = False
                elif code == "1":
                    bold = True
                elif code == "2":
                    dim = True
        lines.append(line)
    return lines


def input_empty(screen, x, y):
    """Whether Codex shows its input field, empty, with the cursor in it (0.178).

    The field is a bold "›" at the left edge, then nothing or a dim hint; below it
    only blank or indented lines, or the rule of the frame Codex may draw around it. A draft is not dim, a dialog's chosen row
    ("› 1. …") neither. Anything not recognised counts as not empty."""
    lines = styled(screen)
    row = max((n for n, line in enumerate(lines) if line and line[0][0] == "›"), default=None)
    if row is None or (x, y) != (2, row) or not lines[row][0][1]:
        return False
    if any(not ch.isspace() and not dim for ch, _, dim in lines[row][1:]) or not all(
            ch.isspace() for ch, _, _ in lines[row][1:2]):
        return False
    return all(not line or line[0][0].isspace() or all(ch == "─" for ch, _, _ in line) for line in lines[row+1:])


def probe(run=subprocess.run):
    """The account's limits as codex_limits.py prints them: {"status": "ok", "five_left": "97", …}. Read-only."""
    try:
        p = run([sys.executable, "-I", str(Path(__file__).with_name("codex_limits.py"))],
                capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return {"status": "error", "reason": type(e).__name__}
    return dict(word.split("=", 1) for word in p.stdout.split() if "=" in word) or {"status": "error", "reason": "empty"}


def back(limits):
    """Whether Codex may work again. A window the plan does not have is "unknown"; at least one must be known."""
    if limits.get("status") != "ok" or limits.get("allowed") != "true":
        return False
    left = [(int(limits[k]), least) for k, least in (("five_left", MIN_FIVE), ("week_left", MIN_WEEK))
            if limits.get(k, "").isdecimal()]
    return bool(left) and all(value >= least for value, least in left)


def reset_at(limits):
    """When the exhausted window comes back, 0 when unknown."""
    times = [int(limits[r]) for left, r, least in (("five_left", "five_reset", MIN_FIVE), ("week_left", "week_reset", MIN_WEEK))
             if limits.get(left, "").isdecimal() and int(limits[left]) < least and limits.get(r, "").isdecimal()]
    return max(times, default=0)


def label(record):
    name = Path(record.repo.path).name
    return name if record.instance == "primary" else f"{name}/{record.instance}"


def tick(app, *, now=time.time, limits=probe, tell=None, typed=None):
    """One look at every Codex. Returns Polish lines about what was done."""
    c, said = app.c, []
    typed = typed or (lambda w: notify.last_key({"HUBI6_PID": str(w.session.pid)}))
    tell = tell or (lambda text: push(c, text))
    with only_one(c) as mine:
        if not mine:
            return said
        state = read_state(c)
        before = json.dumps(state, sort_keys=True)
        t = now()
        state.setdefault("since", t)
        sent = state["sent"] = {k: v for k, v in state.get("sent", {}).items() if t-v["at"] < FORGET}
        told = state["told"] = {k: v for k, v in state.get("told", {}).items() if t-v < FORGET}
        waiting = []
        for w in app.runtime_snapshot().workloads:
            if w.record.kind != "codex" or w.state not in (State.RUNNING, State.ATTACHED) or not w.session:
                continue
            file = app.codex_file(w)
            stop = last_stop(file) if file else None
            if not stop or stop["at"] < state["since"] or t-stop["at"] > FORGET:
                continue
            entry = {"name": label(w.record), "kind": stop["kind"], "at": stop["at"]}
            waiting.append(entry)
            done = sent.get(stop["turn"])
            if done:
                entry["stuck"] = t-done["at"] > STUCK
                if entry["stuck"] and not done.get("told"):
                    done["told"] = True
                    tell(f"Codex {entry['name']} nie ruszył po automatycznym „kontynuuj”. Zajrzyj do niego.")
                continue
            tries = [v["at"] for v in sent.values() if v["file"] == file and t-v["at"] < MANY_WINDOW]
            if len(tries) >= MANY and t-max(tries) < SLOW:
                entry["slow"] = True
                continue
            if stop["kind"] == CAPACITY:
                if t-stop["at"] < CAPACITY_WAIT:
                    continue
            else:
                # The last answer counts only if it came after this stop.
                if t-state.get("checked", 0) >= PROBE_EVERY or state.get("checked", 0) < stop["at"]:
                    state["limits"], state["checked"] = limits(), now()
                if not back(state["limits"]):
                    continue
            if now()-typed(w) < QUIET or guarded(app, w):
                continue
            if last_stop(file) != stop:                 # someone was faster while we asked for the limits
                waiting.remove(entry)
                continue
            sent[stop["turn"]] = {"at": now(), "file": file}
            save(c, state)
            try:
                app.send("codex", w.record.repo.path, w.record.instance, TEXT[stop["kind"]], ready=input_empty)
            except Unavailable as e:                    # nothing was typed: again in a minute
                del sent[stop["turn"]]
                if isinstance(e, NotReady):
                    entry["blocked"] = True
                    if stop["turn"] not in told:
                        told[stop["turn"]] = now()
                        tell(f"Codex {entry['name']} może ruszyć, ale w jego polu jest tekst albo okno wyboru. Zajrzyj do niego.")
                save(c, state)                          # the note on disk must go too
                continue
            except (HubiError, OSError, subprocess.SubprocessError) as e:
                said.append(f"Codex {entry['name']}: wysyłka nie powiodła się ({e})")
                continue
            waiting.remove(entry)
            said.append(f"Codex {entry['name']}: wysłano „kontynuuj”")
            if len(tries)+1 == MANY:
                tell(f"Codex {entry['name']}: to już {MANY}. wznowienie w ciągu 2 godzin. Dalej próbuję najwyżej co 30 minut.")
        state["waiting"] = waiting
        if json.dumps(state, sort_keys=True) != before:
            save(c, state)
    return said


def save(c, state):
    atomic_json(path(c), state)


@contextlib.contextmanager
def only_one(c):
    """The timer and a hand-run tick never overlap; the later one does nothing."""
    fd = os.open(c.state_base/"codex-resume.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def guarded(app, w):
    """Whether the old guard (guard/watchdog.sh) runs, or may run: then it alone writes to Codex."""
    from .guard import Guard
    try:
        status = Guard(app).status(log_lines=0)
        return status.configured and (status.running or status.unit == "unknown")
    except (HubiError, OSError):
        return True


def push(c, text):
    with contextlib.suppress(notify.NotifyError, OSError):
        settings = notify.load(c.config_base, c.state_base)
        if settings:
            notify.send(settings, "Hubi: Codex", text)


# ---- the timer

def units(c):
    folder = c.home/".config/systemd/user"
    return folder/f"{UNIT}.service", folder/f"{UNIT}.timer"


def enabled(c):
    return units(c)[1].is_file()


def unit_texts(hubi, search, home):
    return (f"""[Unit]
Description=Hubi: Codex goes on after a usage limit

[Service]
Type=oneshot
TimeoutStartSec=180
# Every minute: only trouble belongs in the journal; what was sent is in hubi6.log.
LogLevelMax=notice
Environment=HOME={home}
Environment=PATH={search}
ExecStart={hubi} codex-resume tick
""", f"""[Unit]
Description=Hubi: looks every minute for a Codex stopped by a usage limit

[Timer]
OnActiveSec=10s
OnBootSec=2min
OnUnitInactiveSec=1min
AccuracySec=10s

[Install]
WantedBy=timers.target
""")


def switch(app, on, *, run=subprocess.run, env=None, now=time.time):
    c, env = app.c, dict(os.environ if env is None else env)
    service, timer = units(c)
    if not on:
        run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], check=False)
        for p in (service, timer):
            p.unlink(missing_ok=True)
        run(["systemctl", "--user", "daemon-reload"], check=True)
        return
    search = env.get("PATH", "")
    hubi = shutil.which("hubi6", path=search) or shutil.which("hubi", path=search)
    if not hubi:
        raise HubiError("Program unavailable: hubi6")
    for need in ("node", "codex"):
        if not shutil.which(need, path=search):
            raise HubiError(f"Program unavailable: {need}")
    if guarded(app, None):
        raise HubiError("The old guard is running or its state is unknown; first: hubi guard stop")
    if not enabled(c):                                  # stops from before are not ours; switching on again keeps ours
        save(c, {**read_state(c), "since": now()})
    service.parent.mkdir(parents=True, exist_ok=True)
    for p, text in zip((service, timer), unit_texts(hubi, search, c.home)):
        p.write_text(text)
    run(["systemctl", "--user", "daemon-reload"], check=True)
    run(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"], check=True)


# ---- what the owner sees

def summary(c, now=time.time):
    """(style, text) for the menu and hubi list, None when switched off."""
    if not enabled(c):
        return None
    state = read_state(c)
    parts, style = [], "ok"
    for w in state.get("waiting", []):
        if w.get("stuck"):
            parts.append(f"{w['name']} nie ruszył po „kontynuuj”, zajrzyj do niego")
            style = "bad"
        elif w.get("blocked"):
            parts.append(f"{w['name']}: w polu jest tekst albo okno, zajrzyj")
            style = "bad"
        elif w["kind"] == CAPACITY:
            parts.append(f"{w['name']}: model przeciążony, spróbuję sam")
        else:
            at = reset_at(state.get("limits", {})) if state.get("checked", 0) >= w["at"] else 0
            parts.append(f"{w['name']} stoi na limicie, ruszy sam"+(f" ok. {clock(at)}" if at > now() else " po odnowieniu"))
    if parts and style == "ok":
        style = "warn"
    return style, "; ".join(parts) or "pilnuje każdego Codexa, po limicie ruszy go sam"


def clock(at):
    from .guard import when
    return when(at)
