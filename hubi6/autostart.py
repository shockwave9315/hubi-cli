"""Sessions come back after a host restart.

Hubi keeps the list of sessions that should run (state_base/wanted.json): a
start adds one, `hubi stop` removes it, and a session whose agent ended by
itself (EXITED, e.g. /exit) is dropped when Hubi sees it. After a restart a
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


def forget(app, keys):
    keys = set(keys)
    with _lock(app):
        data = load(app.c)
        if keys & set(data):
            _save(app.c, {k: v for k, v in data.items() if k not in keys})


def prune(app, snapshot):
    """Drop sessions whose agent ended by itself; the owner closed them."""
    ended = [w.record.key for w in snapshot.workloads if w.state == State.EXITED]
    if ended and set(ended) & set(load(app.c)):
        forget(app, ended)


def restore(app, *, wait=60, pause=1.0, sleep=time.sleep, say=print):
    """Start every wanted session that is not running. Returns (started, failed)."""
    end = time.monotonic()+wait
    while True:                                  # at boot the tmux runtime may still be starting
        try:
            snapshot = app.runtime_snapshot()
            app.anchored(snapshot)
            break
        except HubiError:
            if time.monotonic() >= end:
                raise
            sleep(2)
    prune(app, snapshot)
    states = {w.record.key: w.state for w in snapshot.workloads}
    started, failed = [], []
    for key, e in load(app.c).items():
        label = f"{e['kind']} {e['repo']} {e['instance']}"
        if key != key_id(e["kind"], e["repo"], e["instance"]):
            continue                              # not written by Hubi; never acted on
        if states.get(key) in LIVE:
            continue
        if not Path(e["repo"]).is_dir():
            say(f"pomijam {label}: katalogu już nie ma; usunięta z listy")
            forget(app, [key])
            continue
        try:
            r = app.start(e["kind"], e["repo"], e["instance"], resume=e["kind"] != "terminal")
            started.append(r.id)
            say(f"wznowiono {label}: {r.id}")
        except HubiError as err:
            failed.append(key)
            say(f"BŁĄD {label}: {err}")
        sleep(pause)
    return started, failed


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

    Sessions get the PATH of the owner's login shell at boot; it must find Hubi
    and every agent now, or the unit is refused."""
    c = app.c
    unit = unit_path(c)
    if on:
        path = login_path(c, run) if path is None else path
        hubi = shutil.which("hubi6", path=path) or shutil.which("hubi", path=path)
        if not hubi:
            raise HubiError("Program unavailable: hubi6")
        for argv in c.agents.values():
            if not shutil.which(argv[0], path=path):
                raise HubiError(f"Program unavailable: {argv[0]}")
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(unit_text(hubi, c.home))
        run(["systemctl", "--user", "daemon-reload"], check=True)
        run(["systemctl", "--user", "enable", f"{UNIT}.service"], check=True)
    else:
        run(["systemctl", "--user", "disable", f"{UNIT}.service"], check=False)
        with contextlib.suppress(FileNotFoundError):
            unit.unlink()
        run(["systemctl", "--user", "daemon-reload"], check=True)
