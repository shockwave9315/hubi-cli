"""Sessions come back after a host restart.

Hubi keeps the list of sessions that should run (state_base/wanted.json): a
start adds one, `hubi stop` removes it, and a session whose agent ended cleanly
by itself (/exit: an agent with status 0, a terminal with any status, never a
signal) is dropped when Hubi sees it. A crashed or killed session stays and
comes back. Nothing is dropped while the host or the user manager is shutting
down: systemd ends every session then, and an open menu would otherwise empty
the list just before the restart. After a restart a
user unit (hubi6-restore.service, after the tmux runtime) starts every listed
session that is not running, each back in its own conversation (Claude and
Codex resume; a terminal starts anew).

The workload records alone cannot tell this: they also hold sessions that were
stopped or ended long ago. Restore is idempotent: sessions already running are
left alone, so it is safe to run at any time (`hubi restore now`).
"""
import contextlib
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import time

from . import restore_wait
from .core.model import HubiError, State, key_id

UNIT = "hubi6-restore"
LIVE = (State.RUNNING, State.ATTACHED)


def path(c):
    return c.state_base/"wanted.json"


def _lock(app):
    return app.store.lock(hashlib.sha256(b"wanted-sessions").hexdigest()[:20])


def load(c):
    """{key: {"kind", "repo", "instance"}}; an unreadable file is an empty list."""
    try:
        data = json.loads(path(c).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for key, e in data.items():
        if (isinstance(e, dict) and isinstance(e.get("kind"), str) and isinstance(e.get("repo"), str)
                and isinstance(e.get("instance"), str)):
            out[key] = {"kind": e["kind"], "repo": e["repo"], "instance": e["instance"]}
    return out


def _save(c, data):
    from .storage import atomic_json
    c.prepare()
    atomic_json(path(c), data)


def want(app, record):
    """A session was started: bring it back after a restart."""
    with _lock(app):
        data = load(app.c)
        entry = {"kind": record.kind, "repo": record.repo.path, "instance": record.instance}
        if data.get(record.key) != entry:
            data[record.key] = entry
            _save(app.c, data)


def shutting_down(run=subprocess.run):
    """Whether the system or this user's manager is stopping (a restart or shutdown under way)."""
    for argv in (["systemctl", "is-system-running"], ["systemctl", "--user", "is-system-running"]):
        try:
            done = run(argv, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if done.stdout.strip() == "stopping":
            return True
    return False


def clean_exit(w):
    """The rule of reap_clean_exit: the owner's own way out, not a crash or a kill."""
    if w.state != State.EXITED:
        return False
    s = w.session
    if s is None or s.exit_status is None or s.exit_signal:
        return False
    return w.record.kind == "terminal" or s.exit_status == 0


def forget(app, keys, *, stopping=shutting_down):
    """Drop sessions from the list; never while the host is shutting down."""
    keys = set(keys)
    if not keys & set(load(app.c)) or stopping():
        return
    with _lock(app):
        data = load(app.c)
        if keys & set(data):
            _save(app.c, {k: v for k, v in data.items() if k not in keys})


def prune(app, snapshot, *, stopping=shutting_down):
    """Drop sessions whose agent ended cleanly by itself; the owner closed them."""
    ended = [w.record.key for w in snapshot.workloads if clean_exit(w)]
    if ended:
        forget(app, ended, stopping=stopping)


def runtime(app, wait, sleep):
    end = time.monotonic()+wait
    while True:                                  # at boot the tmux runtime may still be starting
        try:
            snapshot = app.runtime_snapshot()
            app.anchored(snapshot)
            return snapshot
        except HubiError:
            if time.monotonic() >= end:
                raise
            sleep(2)


def line(text):
    print(text, flush=True)                      # the journal shows it now, not when the unit ends


def restore(app, *, wait=60, pause=1.0, sleep=time.sleep, say=line, stopping=shutting_down, services=restore_wait.wait):
    """Start every wanted session that is not running. Returns (started, failed).

    With addresses in restore.toml the Claude sessions come last, once those
    services answer (restore_wait). Codex and terminals never wait for them."""
    snapshot = runtime(app, wait, sleep)
    prune(app, snapshot, stopping=stopping)
    try:
        settings = restore_wait.load(app.c)
    except HubiError as e:
        settings = restore_wait.Settings()
        say(f"BŁĄD: {e}; nie czekam na żadną usługę")
    started, failed = [], []
    if settings.urls:
        start_missing(app, snapshot, lambda kind: kind != "claude", started, failed, pause, sleep, say, stopping)
        live = {w.record.key for w in snapshot.workloads if w.state in LIVE}
        if any(e["kind"] == "claude" and key not in live for key, e in load(app.c).items()):
            try:
                services(app.c, settings, sleep=sleep, say=say)
            except Exception as e:  # noqa: BLE001 - whatever it is, the sessions come back
                say(f"BŁĄD czekania na usługi: {type(e).__name__}: {e}; wznawiam bez niego")
        # Minutes may have passed: the owner may have started or stopped something meanwhile.
        snapshot = runtime(app, wait, sleep)
        prune(app, snapshot, stopping=stopping)
        start_missing(app, snapshot, lambda kind: kind == "claude", started, failed, pause, sleep, say, stopping)
    else:
        start_missing(app, snapshot, lambda kind: True, started, failed, pause, sleep, say, stopping)
    report_asking(app, started, sleep=sleep, say=say)
    return started, failed


def start_missing(app, snapshot, wanted, started, failed, pause, sleep, say, stopping):
    states = {w.record.key: w.state for w in snapshot.workloads}
    for key, e in load(app.c).items():
        if not wanted(e["kind"]):
            continue
        label = f"{e['kind']} {e['repo']} {e['instance']}"
        if key != key_id(e["kind"], e["repo"], e["instance"]):
            continue                              # not written by Hubi; never acted on
        if states.get(key) in LIVE:
            continue
        if not Path(e["repo"]).is_dir():
            say(f"pomijam {label}: katalogu już nie ma; usunięta z listy")
            forget(app, [key], stopping=stopping)
            continue
        try:
            r = app.start(e["kind"], e["repo"], e["instance"], resume=e["kind"] != "terminal")
            started.append(r.id)
            say(f"wznowiono {label}: {r.id}")
        except Exception as err:  # noqa: BLE001 - one session never stops the others
            failed.append(key)
            say(f"BŁĄD {label}: {err}")
        sleep(pause)


def report_asking(app, started, *, wait=30, sleep=time.sleep, say=print):
    """Name restored sessions that stopped on a dialog (e.g. how to resume a long conversation).

    Hubi never answers it: the choice, like "Don't ask again", is the owner's."""
    if not started:
        return []
    end = time.monotonic()+wait
    before = None
    while True:
        try:
            workloads = [w for w in app.runtime_snapshot().workloads
                         if w.record.id in set(started) and w.record.kind == "claude"]
            statuses = app.claude_statuses(workloads)
        except (HubiError, OSError, AttributeError):
            return []
        # Sessions come up at different speeds: go on until every one says what it
        # does, the same twice (a dialog may open just after the first status).
        settled = len(statuses) == len(workloads) and statuses == before
        if settled or time.monotonic() >= end:
            break
        before = statuses
        sleep(2)
    asking = [w for w in workloads if statuses.get(w.record.id) == "waiting"]
    for w in asking:
        say(f"czeka na Twój wybór: {w.record.kind} {w.record.repo.path} {w.record.instance} (okno Claude w tej sesji)")
    return sorted(w.record.id for w in asking)


LOGIN = "/bin/bash"


def unit_text(hubi, home):
    """A login shell builds the owner's PATH at every boot, so a new node or
    Codex directory is followed; a non-interactive one never opens the menu."""
    command = shlex.quote(f"exec {shlex.quote(str(hubi))} restore now")
    return f"""[Unit]
Description=Hubi: sessions come back after a restart
Wants=hubi6-tmux.service
After=hubi6-tmux.service

[Service]
Type=oneshot
Environment=HOME={home}
ExecStart={LOGIN} -lc {command}

[Install]
WantedBy=default.target
"""


def unit_path(c):
    return c.home/".config/systemd/user"/f"{UNIT}.service"


def enabled(c):
    return unit_path(c).is_file()


def login_path(c, run=subprocess.run):
    """The PATH the owner's non-interactive login shell builds, as the unit will get it."""
    try:
        done = run(["env", "-i", f"HOME={c.home}", LOGIN, "-lc", 'printf %s "$PATH"'],
                   capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HubiError("Cannot read the login shell PATH") from e
    return done.stdout.strip() if done.returncode == 0 else ""


def switch(app, on, *, run=subprocess.run, path=None):
    """Install and enable, or disable and remove, the restore unit.

    Sessions get the PATH of the owner's login shell at boot. It must find Hubi
    and every agent that is used here (on this PATH, or in the list of sessions
    to bring back), or the unit is refused. An agent never installed is no obstacle."""
    c = app.c
    unit = unit_path(c)
    if on:
        path = login_path(c, run) if path is None else path
        hubi = shutil.which("hubi6", path=path) or shutil.which("hubi", path=path)
        if not hubi:
            raise HubiError("Program not on the login shell PATH: hubi6")
        used = {e["kind"] for e in load(c).values()}
        for kind, argv in c.agents.items():
            if not shutil.which(argv[0], path=path) and (kind in used or shutil.which(argv[0])):
                raise HubiError(f"Program not on the login shell PATH: {argv[0]}")
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(unit_text(hubi, c.home))
        run(["systemctl", "--user", "daemon-reload"], check=True)
        run(["systemctl", "--user", "enable", f"{UNIT}.service"], check=True)
    else:
        run(["systemctl", "--user", "disable", f"{UNIT}.service"], check=False)
        with contextlib.suppress(FileNotFoundError):
            unit.unlink()
        run(["systemctl", "--user", "daemon-reload"], check=True)
