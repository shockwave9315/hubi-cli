"""`hubi update`: the newest Hubi from GitHub with one command, sessions included.

It works from its own fresh clone in the cache, so it does not matter where the
person keeps the repository, on which branch, or whether they still have it. The
new version's own tools/upgrade_v6.py does the rest: it refuses while a session
works, installs, brings the sessions back and undoes a broken version.

The open menu asks GitHub a few times a day for the newest commit (`git ls-remote`,
nothing is sent) and says when there is one. Nothing is ever installed by itself.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from .config import private_dir
from .core.model import HubiError
from .storage import atomic_json, private_json

URL = "https://github.com/shockwave9315/hubi-cli.git"
BRANCH = "main"
EVERY = 6*3600                                        # how often the open menu asks GitHub
COMMIT = re.compile(r"[0-9a-f]{40}")


def installed(c):
    """The commit this Hubi was built from, "" when it is not installed. Uncommitted code has a suffix."""
    try:
        return (c.home/".local/lib/hubi6/REVISION").read_text().strip()
    except OSError:
        return ""


def git(*argv, timeout, cwd=None):
    # A public repository: no password question and no credential helper, whatever the answer.
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C.UTF-8")
    try:
        done = subprocess.run(["git", "-c", "credential.helper=", *map(str, argv)], cwd=cwd, env=env, timeout=timeout,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, start_new_session=True)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HubiError(f"git: {type(e).__name__}") from e
    return done


def note(c, head):
    """Remember GitHub's newest commit, and which version was installed when it was read."""
    private_dir(c.cache_base, create=True)
    atomic_json(c.cache_base/"update.json", {"time": time.time(), "head": head, "installed": installed(c)})


def noted(c):
    try:
        data = private_json(c.cache_base/"update.json")
        return data if COMMIT.fullmatch(data["head"]) and data["installed"] == installed(c) and 0 <= time.time()-data["time"] else None
    except (OSError, ValueError, HubiError, KeyError, TypeError):
        return None


def summary(c):
    """(style, text) for the menu when GitHub has another version than the one installed, else None."""
    data = noted(c)
    if not data or not COMMIT.fullmatch(data["installed"]) or data["head"] == data["installed"]:
        return None
    return "ok", "jest nowsza wersja, u = wgraj"


def check(c, url=URL):
    done = git("ls-remote", "--exit-code", url, "refs/heads/"+BRANCH, timeout=20)
    head = done.stdout.split()[0] if done.returncode == 0 and done.stdout.split() else ""
    if COMMIT.fullmatch(head):
        note(c, head)


def watch(c):
    """While the menu is open: ask GitHub now and then, in the background, silently when there is no network."""
    if not COMMIT.fullmatch(installed(c)):
        return

    def look():
        while True:
            data = noted(c)
            try:
                if not data or time.time()-data["time"] > EVERY:
                    check(c)
            except (HubiError, OSError):
                pass
            time.sleep(3600)
    threading.Thread(target=look, name="hubi-update", daemon=True).start()


def fetch(c, url=URL):
    """A fresh clone of the newest version; the old one is replaced only by a complete one."""
    work = c.cache_base/"upgrade"
    private_dir(c.cache_base, create=True)
    private_dir(work, create=True)
    staging, source = tempfile.mkdtemp(prefix=".source-", dir=work), work/"source"
    try:
        done = git("clone", "--quiet", "--single-branch", "--branch", BRANCH, url, staging+"/hubi", timeout=300)
        if done.returncode:
            raise HubiError("Could not download Hubi from GitHub; nothing changed")
        shutil.rmtree(source, ignore_errors=True)
        os.rename(staging+"/hubi", source)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return source


def run(c, now=False, back=False, url=URL):
    """Update, or go back to the version before the last update. Returns the exit code of the upgrade tool."""
    here = installed(c)
    if not here:
        raise HubiError("Hubi is not installed; see the README")
    source = c.cache_base/"upgrade"/"source"
    if not back or not (source/"tools/upgrade_v6.py").is_file():
        print("Pobieram najnowszą wersję z GitHuba…", flush=True)
        source = fetch(c, url)
    if not back:
        head = git("rev-parse", "HEAD", cwd=source, timeout=20).stdout.strip()
        # A version with work that is not on GitHub would be lost without a word.
        if not COMMIT.fullmatch(here) or git("merge-base", "--is-ancestor", here, head, cwd=source, timeout=20).returncode:
            raise HubiError("The installed Hubi has changes that are not on GitHub; nothing changed. Update it from its own directory: make upgrade")
        note(c, head)
    sys.stdout.flush()
    argv = [sys.executable, "-B", str(source/"tools/upgrade_v6.py"), *(["--now"] if now else []), *(["--back"] if back else [])]
    return subprocess.run(argv, cwd=source, env=dict(os.environ, HUBI_UPDATE="1")).returncode
