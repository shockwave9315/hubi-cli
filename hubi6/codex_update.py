"""Codex updates without the start-up prompt: only while no Codex runs, checked, with a way back.

Codex starts with check_for_update_on_startup=false, because its update prompt
preselects "Update now" and any Enter (a paste, the guard) installed the update
and ended the session. That left Codex never updating. This updates it from
npm at a quiet moment (a nightly user timer or `hubi codex-update now`):

- never while any codex process of this user runs: `npm install -g` replaces
  the package directory a running session uses (bin/codex, codex-code-mode-host,
  rg, bwrap; ~/.codex/tmp/arg0 links to the binary);
- under a lock Hubi's Codex start shares, so a start waits for the install
  instead of failing with a missing program (a codex started by hand outside
  Hubi is seen only by the process check, a few seconds before npm runs);
- checked after install: the version, the flags Hubi starts Codex with, and the
  check_for_update_on_startup key in the binary (an unknown -c key is accepted
  silently, so --help alone would miss its removal);
- on failure back to the previous version, which is then skipped until a newer
  one is published; `hubi codex-update back` does the same by hand.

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
def locked(c, *, exclusive, wait):
    """Exclusive for an update, shared for a Codex start. Raises after `wait` seconds."""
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
                if time.monotonic() >= end:
                    raise HubiError("Codex update in progress; try again in a minute" if not exclusive
                                    else "Another Codex update or start holds the lock")
                time.sleep(.2)
        yield
    finally:
        os.close(fd)


def start_lock(c, wait=900):
    """What Hubi's Codex start holds until the agent has started."""
    return locked(c, exclusive=False, wait=wait)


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
    def __init__(self, c, *, run=subprocess.run, processes=codex_processes, now=time.time, env=None):
        self.c, self.run, self.processes, self.now = c, run, processes, now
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
        """Why the installed Codex is not usable as Hubi starts it, or None."""
        now = self.installed()
        if now != version:
            return f"codex --version reports {now or 'nothing'}, expected {version}"
        argv = list(self.c.agents["codex"])
        try:
            done = self.call(*argv, "--help", timeout=60)
        except (HubiError, OSError, subprocess.TimeoutExpired) as e:
            return f"codex did not start: {e}"
        if done.returncode != 0:
            return f"codex refused Hubi's flags ({' '.join(argv[1:])}): "+tail(done.stderr)
        key = self.key_present()
        if key is False:
            return "check_for_update_on_startup is gone from the Codex binary: its update prompt would be back"
        return None

    def install(self, version):
        done = self.call("npm", "install", "-g", f"{PACKAGE}@{version}", timeout=900)
        return None if done.returncode == 0 else "npm install failed: "+tail(done.stderr)

    # ---- actions

    def update(self, *, wait=5):
        """Install the newest Codex if it is safe now. Returns the saved state."""
        state = read_state(self.c)
        skipped = list(state.get("skipped", []))
        state.update(checked=self.now())
        try:
            current = self.installed()
            latest = self.latest()
            state["available"] = latest
            if current == latest:
                return self.save(state, result="current", detail=f"Codex {current} is the newest")
            if latest in skipped:
                return self.save(state, result="skipped", detail=f"{latest} was rejected; waiting for a newer version")
            if self.processes():
                return self.save(state, result="waiting", detail=f"{current} → {latest} waits until no Codex runs")
            try:
                lock = locked(self.c, exclusive=True, wait=wait)
                lock.__enter__()
            except HubiError:                         # a Codex start is under way
                return self.save(state, result="waiting", detail=f"{current} → {latest} waits until no Codex runs")
            try:
                running = self.processes()            # again, under the lock, just before npm
                if running:
                    return self.save(state, result="waiting", detail=f"{current} → {latest} waits until no Codex runs")
                failure = self.install(latest) or self.problem(latest)
                if failure is None:
                    return self.save(state, result="updated", detail=f"{current} → {latest}",
                                     **{"from": current, "to": latest, "at": self.now()})
                return self.go_back(state, current, latest, failure)
            finally:
                lock.__exit__(None, None, None)
        except (HubiError, OSError, subprocess.TimeoutExpired) as e:
            return self.save(state, result="failed", detail=str(e))

    def back(self, *, wait=5):
        """Return to the version before the last update and skip the one that came."""
        state = read_state(self.c)
        old, new = state.get("from"), state.get("to")
        if not old or not new:
            raise HubiError("No earlier Codex version recorded; nothing to go back to")
        if self.processes():
            raise HubiError("Codex is running; close every Codex session first")
        with locked(self.c, exclusive=True, wait=wait):
            if self.processes():
                raise HubiError("Codex is running; close every Codex session first")
            return self.go_back(state, old, new, "returned by hand")

    def go_back(self, state, old, new, why):
        skipped = sorted(set(state.get("skipped", []))|{new})
        if not old:
            return self.save(state, result="broken", detail=f"{new}: {why}; no earlier version known", skipped=skipped,
                             repair=f"npm install -g {PACKAGE}")
        failure = self.install(old) or self.problem(old)
        if failure is None:
            return self.save(state, result="rolled_back", detail=f"{new} rejected ({why}); back to {old}",
                             skipped=skipped, **{"from": None, "to": old, "at": self.now()})
        return self.save(state, result="broken", detail=f"{new} rejected ({why}); going back to {old} failed: {failure}",
                         skipped=skipped, repair=f"npm install -g {PACKAGE}@{old}")

    def save(self, state, **changes):
        state = {k: v for k, v in state.items() if k != "repair"}
        state.update(changes)
        write_state(self.c, state)
        return state


def tail(text, limit=300):
    text = " ".join((text or "").split())
    return text[-limit:] if text else "no message"


def summary(state, now=None):
    """One Polish line for the menu and `hubi list`, or None when there is nothing to say."""
    now = time.time() if now is None else now
    result, detail = state.get("result"), state.get("detail", "")
    if result == "broken":
        return "bad", f"Codex może NIE DZIAŁAĆ: {detail}. Napraw: {state.get('repair', 'npm install -g '+PACKAGE)}"
    if result == "rolled_back":
        return "warn", f"{detail}; pominięta: {', '.join(state.get('skipped', []))}"
    if result == "failed":
        return "warn", f"aktualizacja nie powiodła się: {detail}"
    if result == "waiting":
        return "warn", f"aktualizacja {detail.split(' waits')[0]} czeka na zamknięcie Codexa"
    if result == "skipped":
        return "muted", f"pominięta {state.get('available', '?')} (odrzucona); czeka na nowszą"
    if result == "updated" and now-float(state.get("at") or 0) < SHOW_UPDATED_FOR:
        return "ok", f"zaktualizowany {state.get('from')} → {state.get('to')} ({when(state.get('at'))}); powrót: hubi codex-update back"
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
Description=Hubi: Codex update while no Codex runs

[Service]
Type=oneshot
Environment=HOME={home}
Environment=PATH={path}
ExecStart={hubi} codex-update auto
"""
    timer = f"""[Unit]
Description=Hubi: nightly Codex update (04:00 {ZONE})

[Timer]
OnCalendar=*-*-* 04:00:00 {ZONE}
Persistent=false

[Install]
WantedBy=timers.target
"""
    return service, timer


def timer(c, on, *, run=subprocess.run, env=None):
    """Install and start, or stop and remove, the nightly update timer."""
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
        run(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"], check=True)
    else:
        run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], check=False)
        for p in (service, timer_file):
            with contextlib.suppress(FileNotFoundError):
                p.unlink()
        run(["systemctl", "--user", "daemon-reload"], check=True)
