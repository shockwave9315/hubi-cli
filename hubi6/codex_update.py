"""Codex updates without the start-up prompt: only while Codex rests, checked, with a way back.

Codex starts with check_for_update_on_startup=false, because its update prompt
preselects "Update now" and any Enter (a paste, the guard) installed the update
and ended the session. That left Codex never updating. This updates it from
npm at a quiet moment (a user timer: at 4:00, then every ten minutes until it
worked; or `hubi codex-update now`):

- never while any codex process of this user runs: `npm install -g` replaces
  the package directory a running session uses (bin/codex, codex-code-mode-host,
  rg, bwrap; ~/.codex/tmp/arg0 links to the binary). Hubi's own sessions are
  closed first, when all of them rest, and brought back in their conversations
  (codex_restart); a version on which one does not come back is undone;
- under a lock Hubi's Codex start shares, so a start waits for the install
  instead of failing with a missing program (a codex started by hand outside
  Hubi is seen only by the process check, a few seconds before npm runs);
- checked after install: the version, the flags Hubi starts Codex with, and the
  check_for_update_on_startup key in the binary (an unknown -c key is accepted
  silently, so --help alone would miss its removal);
- on failure back to the previous version, which is then skipped until a newer
  one is published; `hubi codex-update back` does the same by hand.

Once npm has started, every path ends as updated, rolled_back or broken (with a
repair command): a timeout or an error counts as a failure, never as "failed".
Before npm the state says "installing" with from/to, so an install cut short
from outside (a host restart, a killed process) is finished or undone by the
next run. State texts are Polish: the menu and `hubi list` show them.

Results go to a state file the menu and `hubi list` show, not only the journal.
"""
import contextlib
import errno
import fcntl
import json
import mmap
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

from .core.model import HubiError

PACKAGE = "@openai/codex"
KEY = b"check_for_update_on_startup"
VERSION = re.compile(r"\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)\b")
UNIT = "hubi6-codex-update"
ZONE = "Europe/Warsaw"
SHOW_UPDATED_FOR = 7*86400    # the menu mentions a finished update for a week


def state_path(c):
    return c.state_base/"codex-update.json"


def lock_path(c):
    return c.state_base/"codex-update.lock"


@contextlib.contextmanager
def locked(c, *, exclusive, wait, on_wait=None):
    """Exclusive for an update, shared for a Codex start. Raises after `wait` seconds.

    on_wait() is called once if the lock is not free at the first try."""
    c.state_base.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(lock_path(c), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        end = time.monotonic()+wait
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if on_wait:
                    on_wait()
                    on_wait = None
                if time.monotonic() >= end:
                    raise HubiError("Codex update in progress; try again in a minute" if not exclusive
                                    else "Another Codex update or start holds the lock")
                time.sleep(.2)
        yield
    finally:
        os.close(fd)


def start_lock(c, wait=900, on_wait=None):
    """What Hubi's Codex start holds until the agent has started."""
    return locked(c, exclusive=False, wait=wait, on_wait=on_wait)


WAIT_NOTICE = "Trwa aktualizacja Codexa, czekam (najwyżej 15 min)…"


def installing(c):
    """Whether an update holds the lock now (for a start's progress text)."""
    try:
        with locked(c, exclusive=False, wait=0):
            return False
    except HubiError:
        return True


def read_state(c):
    try:
        data = json.loads(state_path(c).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(c, data):
    path = state_path(c)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    os.replace(tmp, path)


def codex_processes(uid=None, proc=Path("/proc"), me=None):
    """PIDs of this user's Codex processes: the native binary or its node launcher."""
    uid = os.getuid() if uid is None else uid
    me = os.getpid() if me is None else me
    found = []
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == me:
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            comm = (entry/"comm").read_text().strip()
            argv = (entry/"cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        words = [a.decode(errors="replace") for a in argv[:3] if a]
        if comm == "codex" or any(w.endswith("/bin/codex") or "/@openai/codex" in w or w.endswith("/codex.js") for w in words):
            found.append(int(entry.name))
    return sorted(found)


class Updater:
    def __init__(self, c, *, run=subprocess.run, processes=codex_processes, now=time.time, env=None, sessions=None):
        self.c, self.run, self.processes, self.now, self.sessions = c, run, processes, now, sessions
        self.env = dict(os.environ if env is None else env)

    # ---- facts

    def call(self, *argv, timeout=60):
        program = shutil.which(argv[0], path=self.env.get("PATH"))
        if not program:
            raise HubiError(f"Program unavailable: {argv[0]}")
        return self.run([program, *argv[1:]], capture_output=True, text=True, timeout=timeout, env=self.env)

    def installed(self):
        try:
            done = self.call("codex", "--version", timeout=30)
        except (HubiError, OSError, subprocess.TimeoutExpired):
            return None
        match = VERSION.search(done.stdout or "")
        return match[1] if done.returncode == 0 and match else None

    def latest(self):
        done = self.call("npm", "view", PACKAGE, "version", timeout=120)
        match = VERSION.search(done.stdout or "")
        if done.returncode != 0 or not match:
            raise HubiError("npm did not report the newest Codex version: "+tail(done.stderr))
        return match[1]

    def package_root(self):
        done = self.call("npm", "root", "-g", timeout=60)
        return Path(done.stdout.strip())/PACKAGE if done.returncode == 0 and done.stdout.strip() else None

    def key_present(self):
        """True/False whether the Codex binary still knows the key; None when no binary was found."""
        root = self.package_root()
        if root is None or not root.is_dir():
            return None
        binaries = [p for p in root.rglob("codex") if p.is_file() and p.stat().st_size > 1_000_000]
        if not binaries:
            return None
        for path in binaries:
            with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
                if m.find(KEY) < 0:
                    return False
        return True

    def problem(self, version):
        """Why the installed Codex is not usable as Hubi starts it, or None. Never raises.

        Sets self.key_checked: False when no Codex binary was found to search."""
        self.key_checked = False
        try:
            now = self.installed()
            if now != version:
                return f"codex --version podaje {now or 'nic'} zamiast {version}"
            argv = list(self.c.agents["codex"])
            try:
                done = self.call(*argv, "--help", timeout=60)
            except (HubiError, OSError, subprocess.TimeoutExpired) as e:
                return f"codex się nie uruchomił: {failure_text(e)}"
            if done.returncode != 0:
                return f"codex odrzuca flagi Hubi ({' '.join(argv[1:])}): "+tail(done.stderr)
            key = self.key_present()
        except Exception as e:  # noqa: BLE001 - any failure of the check is a failed check
            return f"sprawdzenie nie powiodło się: {failure_text(e)}"
        if key is False:
            return "w Codexie nie ma już check_for_update_on_startup: wróciłoby okno aktualizacji przy starcie"
        self.key_checked = key is True
        return None

    def install(self, version):
        """None, or why npm did not install this version. Never raises."""
        try:
            done = self.call("npm", "install", "-g", f"{PACKAGE}@{version}", timeout=900)
        except subprocess.TimeoutExpired:
            return "npm install przekroczył 15 min"
        except (HubiError, OSError) as e:
            return "npm install: "+failure_text(e)
        return None if done.returncode == 0 else "npm install nie powiódł się: "+tail(done.stderr)

    def try_version(self, version):
        """Install and check one version: None when it works, else why not. Never raises."""
        return self.install(version) or self.problem(version)

    # ---- actions

    def auto(self):
        """What the timer runs every ten minutes: the state, or None when there is nothing to do."""
        from .codex_restart import TRIES
        state = read_state(self.c)
        result = state.get("result")
        night = due(state, self.now()) or result == "failed"      # npm did not answer: ask it again
        if not night and result not in ("waiting", "installing") and not (result == "broken" and state.get("why")) and not any(
                e["tries"] < TRIES for e in state.get("restarting", [])):
            return None
        return self.update(night=night)

    def update(self, *, wait=5, night=True):
        """Install the newest Codex if it is safe now. Returns the saved state.

        Unfinished business comes first and nothing hides it: sessions an update
        closed come back, a broken install (Codex may not run) is repaired, an
        interrupted one is finished. night=False: a retry, no new look at npm."""
        state = read_state(self.c)
        if state.get("restarting") and self.sessions and not state.get("installing") and not state.get("broken"):
            state = self.locked_return(state, wait, night)
        state.update(checked=self.now())
        try:
            if state.get("installing"):
                return self.under_lock(state, wait, self.resume_interrupted, self.interrupted_but_whole)
            if state.get("broken"):
                return self.under_lock(state, wait, self.repair, self.repaired)
            current = self.installed()
            latest = self.latest() if night or not state.get("available") else state["available"]
            state["available"] = latest
            if current == latest:
                return self.save(state, result="current", detail=f"Codex {current} jest najnowszy")
            if latest in state.get("skipped", []):
                return self.save(state, result="skipped", detail=f"{latest} odrzucona; czekam na nowszą")
            waiting = dict(result="waiting", detail=f"{current or '?'} → {latest}", why=None)
            if self.processes() and not self.sessions:
                return self.save(state, **waiting)
            try:
                lock = locked(self.c, exclusive=True, wait=wait)
                lock.__enter__()
            except HubiError:                         # a Codex start is under way
                return self.save(state, **{**waiting, "why": "Codex właśnie startuje albo dostaje wiadomość"})
            try:
                state, why = self.close_all({**state, **waiting})      # again, under the lock, just before npm
                if why:
                    return self.save(state, why=why)
                # From here on every path ends updated, rolled_back or broken.
                state = self.save(state, result="installing", detail=f"{current or '?'} → {latest}", why=None,
                                  installing={"action": "update", "from": current, "to": latest, "at": self.now()})
                state = self.finish(state, current, latest, self.try_version(latest))
                return self.come_back(state)
            finally:
                lock.__exit__(None, None, None)
        except (HubiError, OSError, subprocess.TimeoutExpired) as e:
            if state.get("installing") or state.get("broken"):
                return self.save(state, checked=self.now())   # never hide unfinished business behind "failed"
            return self.save(state, result="failed", detail=failure_text(e))

    def gone(self, wait=5):
        end = time.monotonic()+wait
        while self.processes():
            if time.monotonic() >= end:
                return False
            time.sleep(.1)
        return True

    def close_all(self, state):
        """(state, None) once no Codex runs, else (state, why not now). Under the lock."""
        if not self.processes():
            return state, None
        if not self.sessions:
            return state, "Codex działa"
        try:
            found, why = self.sessions.ready(self.processes())
        except (HubiError, OSError) as e:             # nothing was touched: a retry, not a failure
            found, why = [], "nie da się teraz ocenić sesji: "+failure_text(e)
        if not found:
            return state, why
        # Noted before the first one stops: a run cut short here is completed by the next.
        state = self.save(state, restarting=self.sessions.entries(found, state.get("restarting", [])))
        try:
            self.sessions.close(found)
            why = None if self.gone() else "Codex nie zakończył się po zamknięciu sesji"
        except Exception as e:  # noqa: BLE001 - whatever it was, the closed ones come back
            why = failure_text(e)
        return (state, None) if why is None else (self.come_back(state), why)

    def come_back(self, state, *, night=True):
        """Start the closed sessions again, under the lock.

        A new version is undone when a session ends by itself on it, for the first
        time; if it ends on the old one too, the session is at fault, not the
        version. "unproven": installed, but no session has been started on it yet."""
        entries = state.get("restarting", [])
        if not entries or not self.sessions:
            return state
        results = self.sessions.bring_back(entries, due=night)
        last = state.get("last_update") or {}
        old, new = last.get("from"), last.get("to")
        ended = [e for e, outcome in results if outcome == "ended" and not e["tries"]]
        if ended and state.get("unproven") and old:
            back = [e for e, outcome in results if outcome != "gone"]
            self.sessions.close_again(back)
            names = ", ".join(Path(e["repo"]).name+("" if e["instance"] == "primary" else "/"+e["instance"]) for e in ended)
            if self.gone():
                state = self.go_back(state, old, new, f"sesja {names} nie wstała na tej wersji")
            results = self.sessions.bring_back(back)
            if state.get("result") == "rolled_back" and all(outcome == "ended" for e, outcome in results if e in ended):
                state = {**state, "result": "waiting", "detail": f"{old} → {new}", "skipped": [v for v in state["skipped"] if v != new],
                         "why": f"sesja {names} nie wstaje na żadnej wersji; następna próba już jej nie uwzględni"}
        left = self.sessions.left(results)
        return self.save({k: v for k, v in state.items() if k not in ("restarting", "unproven")}, **({"restarting": left} if left else {}))

    def locked_return(self, state, wait, night):
        """Sessions a cut-off run left closed, or whose start failed."""
        try:
            with locked(self.c, exclusive=True, wait=wait):
                return self.come_back(state, night=night)
        except HubiError:                             # a Codex start holds it: next time
            return state

    def under_lock(self, state, wait, action, settled):
        """Run action(state) with no Codex running and the update lock held; else say why not.

        settled(state): the outcome when nothing has to be installed, so nothing is closed for it."""
        if self.processes() and not self.sessions:
            return self.save(state)
        try:
            lock = locked(self.c, exclusive=True, wait=wait)
            lock.__enter__()
        except HubiError:                             # a Codex start holds it: next time
            return self.save(state)
        try:
            if self.processes():
                if not self.sessions:
                    return self.save(state)
                done = settled(state)
                if done:
                    return self.come_back(done)
                state, why = self.close_all(state)
                if why:
                    return self.save(state, why=why)
            return self.come_back(action({k: v for k, v in state.items() if k != "why"}))
        finally:
            lock.__exit__(None, None, None)

    def interrupted_but_whole(self, state):
        job = state["installing"]
        if job.get("action") == "back" or not job.get("to") or self.problem(job["to"]):
            return None
        return self.finish({k: v for k, v in state.items() if k != "why"}, job.get("from"), job["to"], None)

    def repaired(self, state):
        here = state["broken"].get("to") or self.installed()
        if not here or self.problem(here):
            return None
        return self.save({k: v for k, v in state.items() if k not in ("broken", "repair", "why")},
                         result="rolled_back", detail=f"Codex {here} działa znowu (naprawiony ręcznie)")

    def resume_interrupted(self, state):
        """An install that ended without a result (restart, killed): finish what it was doing."""
        job = state.get("installing") or {}
        old, new = job.get("from"), job.get("to")
        if job.get("action") == "back":
            # Going back to `new` (the good version); `old` is already in skipped.
            return self.return_to(state, new, old, "powrót przerwany")
        failure = self.problem(new) if new else "nie wiadomo, którą wersję instalowano"
        if failure is None:
            return self.finish(state, old, new, None)
        return self.go_back(state, old, new, "instalacja przerwana; "+failure)

    def repair(self, state):
        """Codex was left broken: install the version the way back aimed at."""
        done = self.repaired(state)
        if done:
            return done
        return self.return_to(state, state["broken"].get("to"), state["broken"].get("rejected"), "naprawa po nieudanym powrocie")

    def finish(self, state, old, new, failure):
        state = {k: v for k, v in state.items() if k != "installing"}
        if failure is None:
            done = {"from": old, "to": new, "at": self.now(), "key_checked": getattr(self, "key_checked", False)}
            unproven = {"unproven": True} if state.get("restarting") else {}
            return self.save(state, result="updated", detail=f"{old or '?'} → {new}", last_update=done, **unproven)
        return self.go_back(state, old, new, failure)

    def back(self, *, wait=5):
        """Return to the version before the last update and skip the one that came."""
        state = read_state(self.c)
        if state.get("installing") or state.get("broken"):
            raise HubiError("A Codex update is unfinished; run hubi codex-update now")
        last = state.get("last_update") or {}
        old, new = last.get("from"), last.get("to")
        if not old or not new:
            raise HubiError("No earlier Codex version recorded; nothing to go back to")
        if self.processes():
            raise HubiError("Codex is running; close every Codex session first")
        with locked(self.c, exclusive=True, wait=wait):
            if self.processes():
                raise HubiError("Codex is running; close every Codex session first")
            now = self.installed()
            if now != new:
                raise HubiError(f"Installed Codex {now or 'none'} is not the last update {new}; not going back")
            return self.go_back(state, old, new, "cofnięta ręcznie")

    def go_back(self, state, old, new, why):
        if not old:
            state = {k: v for k, v in state.items() if k != "installing"}
            skipped = sorted(set(state.get("skipped", []))|({new} if new else set()))
            return self.save(state, result="broken", detail=f"{new or '?'} odrzucona ({why}); poprzednia wersja nieznana",
                             skipped=skipped, broken={"to": None, "rejected": new}, repair=f"npm install -g {PACKAGE}")
        return self.return_to(state, old, new, why)

    def return_to(self, state, old, new, why):
        """Install `old` again, `new` rejected. Saved before npm, so an interruption finishes the return."""
        skipped = sorted(set(state.get("skipped", []))|({new} if new else set()))
        state = self.save(state, result="installing", detail=f"powrót {new or '?'} → {old}", skipped=skipped,
                          installing={"action": "back", "from": new, "to": old, "at": self.now()})
        failure = self.try_version(old) if old else "poprzednia wersja nieznana"
        state = {k: v for k, v in state.items() if k not in ("installing", "broken", "repair")}
        if failure is None:
            return self.save(state, result="rolled_back", detail=f"{new or '?'} odrzucona ({why}); wrócił {old}",
                             last_update=None)
        repair = f"npm install -g {PACKAGE}@{old}" if old else f"npm install -g {PACKAGE}"
        return self.save(state, result="broken", detail=f"{new or '?'} odrzucona ({why}); powrót do {old or '?'} nie powiódł się: {failure}",
                         broken={"to": old, "rejected": new}, repair=repair)

    def save(self, state, **changes):
        state = dict(state)
        state.update(changes)
        write_state(self.c, state)
        return state


def due(state, now):
    """Whether tonight's look at npm (4:00 Polish time) is still to be done."""
    import datetime
    try:
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(ZONE)
    except Exception:  # noqa: BLE001 - a host without the time zone database: 4:00 UTC rather than never
        zone = datetime.timezone.utc
    local = datetime.datetime.fromtimestamp(now, zone)
    night = local.replace(hour=4, minute=0, second=0, microsecond=0)
    if night > local:
        night = (night-datetime.timedelta(days=1)).replace(hour=4)
    return float(state.get("checked") or 0) < night.timestamp()


def failure_text(e):
    """A failure in Polish where Hubi has the wording."""
    if isinstance(e, subprocess.TimeoutExpired):
        return f"przekroczony czas ({int(e.timeout)} s)"
    try:
        from .i18n import pl
        return pl(str(e))
    except Exception:  # noqa: BLE001 - a display detail
        return str(e)


def tail(text, limit=300):
    text = " ".join((text or "").split())
    return text[-limit:] if text else "bez komunikatu"


def summary(state, now=None):
    """One Polish line for the menu and `hubi list`, or None when there is nothing to say."""
    now = time.time() if now is None else now
    result, detail = state.get("result"), state.get("detail", "")
    closed = [Path(e["repo"]).name+("" if e["instance"] == "primary" else "/"+e["instance"]) for e in state.get("restarting", [])]
    if closed and result not in ("broken", "installing"):
        return "bad", f"Codex {', '.join(closed)} po aktualizacji jeszcze nie wstał; uruchom teraz: hubi codex-update now"
    if result == "broken":
        waits = f"; naprawię sam, ale: {state['why']}" if state.get("why") else ""
        return "bad", f"Codex może NIE DZIAŁAĆ: {detail}. Napraw: {state.get('repair', 'npm install -g '+PACKAGE)}{waits}"
    if result == "installing" and state.get("why"):
        return "warn", f"aktualizacja {detail} została przerwana; dokończę ją sam, ale: {state['why']}"
    if result == "installing":
        return "warn", f"aktualizacja {detail} trwa albo została przerwana; dokończ teraz: hubi codex-update now"
    if result == "rolled_back":
        return "warn", f"{detail}; pominięte: {', '.join(state.get('skipped', []))}"
    if result == "failed":
        return "warn", f"aktualizacja nie powiodła się: {detail}"
    if result == "waiting":
        return "warn", f"aktualizacja {detail} czeka: {state.get('why') or 'Codex działa'}"
    last = state.get("last_update") or {}
    if last.get("to") and now-float(last.get("at") or 0) < SHOW_UPDATED_FOR:
        unchecked = "" if last.get("key_checked") else "; klucza check_for_update_on_startup nie sprawdzono"
        return "ok", f"zaktualizowany {last.get('from') or '?'} → {last['to']} ({when(last.get('at'))}){unchecked}; powrót: hubi codex-update back"
    if result == "skipped":
        return "muted", f"pominięta {state.get('available', '?')} (odrzucona); czeka na nowszą"
    return None


def when(ts):
    try:
        from zoneinfo import ZoneInfo
        import datetime
        return datetime.datetime.fromtimestamp(float(ts), ZoneInfo(ZONE)).strftime("%d.%m %H:%M")
    except Exception:  # noqa: BLE001 - a display detail
        return "?"


# ---- the nightly timer

def unit_texts(hubi, path, home):
    service = f"""[Unit]
Description=Hubi: Codex update while Codex rests

[Service]
Type=oneshot
# 3 = waiting until every Codex rests: normal, not a failure.
SuccessExitStatus=3
Environment=HOME={home}
Environment=PATH={path}
ExecStart={hubi} codex-update auto
"""
    timer = f"""[Unit]
Description=Hubi: Codex update (04:00 {ZONE}, then every 10 min until it worked)

[Timer]
OnCalendar=*:0/10
Persistent=false

[Install]
WantedBy=timers.target
"""
    return service, timer


def timer(c, on, *, run=subprocess.run, env=None):
    """Install and start, or stop and remove, the update timer."""
    env = dict(os.environ if env is None else env)
    units = c.home/".config/systemd/user"
    service, timer_file = units/f"{UNIT}.service", units/f"{UNIT}.timer"
    if on:
        hubi = shutil.which("hubi6", path=env.get("PATH")) or shutil.which("hubi", path=env.get("PATH"))
        if not hubi:
            raise HubiError("Program unavailable: hubi6")
        for need in ("npm", "node", "codex"):
            if not shutil.which(need, path=env.get("PATH")):
                raise HubiError(f"Program unavailable: {need}")
        units.mkdir(parents=True, exist_ok=True)
        texts = unit_texts(hubi, env.get("PATH", ""), c.home)
        service.write_text(texts[0])
        timer_file.write_text(texts[1])
        run(["systemctl", "--user", "daemon-reload"], check=True)
        run(["systemctl", "--user", "enable", f"{UNIT}.timer"], check=True)
        run(["systemctl", "--user", "restart", f"{UNIT}.timer"], check=True)    # a changed schedule counts at once
    else:
        run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], check=False)
        for p in (service, timer_file):
            with contextlib.suppress(FileNotFoundError):
                p.unlink()
        run(["systemctl", "--user", "daemon-reload"], check=True)
