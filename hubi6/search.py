"""Search every past Claude and Codex conversation: `hubi search WORDS`.

The index and the search are agentsview (github.com/kenn-io/agentsview, MIT),
one pinned release checked against the SHA-256 below. Hubi downloads it only on
`hubi search --on` and keeps it with its index in ~/.cache/hubi6/search (0700):
all of it can be built again from the transcripts, and uninstalling Hubi
removes it.

agentsview is a server with a web page. Hubi does not leave it running: each
search starts it on 127.0.0.1 with a token, lets it read what is new, asks, and
ends it (about half a second; no memory in between). setpriv ends it also when
Hubi itself is killed. A lock makes searches wait for one another.

It fetches model prices from the internet at every start, even with the update
check off, and has no switch for that. A search needs no network, so its proxy
is a closed local port: nothing leaves the host.
"""
import contextlib
import fcntl
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile
import time
import urllib.request

from .config import private_dir

VERSION = "0.53.0"
SUMS = {"x86_64": ("amd64", "875b6d56302733ed0360ab4a1bf08f61bd3133423f61fd713331d77e977bffc6"),
        "aarch64": ("arm64", "4721c9592771db7bd7a62ff34a1495470c122c5ac45ccf2ed6164fe737921f41")}
URL = "https://github.com/kenn-io/agentsview/releases/download/v{v}/agentsview_{v}_linux_{arch}.tar.gz"
PAGES = 10                                             # of 500 matches; a word found more often says so
LARGEST = 300 << 20                                    # the archive is about 60 MB
SPACE = 2 << 30                                        # program 213 MB, index about as large as the transcripts' text
SPOT = re.compile(r"((?:[a-z]+:)?[0-9A-Za-z][0-9A-Za-z_.-]*)(?::(\d+))?")
# Hubi and other sessions type into a session too, and its transcript records that as the user's words.
RELAYED = re.compile(r"\A\s*(?:<pasted_content[^>]*>\s*)?(?:Tu |Od mastera|Od (?:claude|codex)|\[Hubi|\[podmiana Hubi)|\[Hubi, (?:zlecenie|odpowiedź)|\(wiadomość automatyczna|<cross-session-message|\[Cross-session")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


class SearchError(Exception):
    pass


def folder(c):
    return c.cache_base/"search"


def program(c):
    return folder(c)/f"agentsview-{VERSION}"


def enabled(c):
    """Turned on, also when this Hubi wants a newer program than the one downloaded."""
    return any(folder(c).glob("agentsview-*"))


def plain(text):
    """Conversations hold raw terminal output: no control characters on the owner's screen."""
    return CONTROL.sub("", str(text).replace("\r", ""))


@contextlib.contextmanager
def locked(c, wait=60):
    private_dir(c.cache_base, create=True)
    private_dir(folder(c), create=True)
    fd = os.open(folder(c)/"lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        end = time.monotonic()+wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise SearchError("trwa inne szukanie albo budowanie spisu; spróbuj za chwilę") from None
                time.sleep(.1)
        yield
    finally:
        os.close(fd)


# ---- the program

def fetch(url):
    with urllib.request.urlopen(url, timeout=60) as answer:
        data = answer.read(LARGEST+1)
    if len(data) > LARGEST:
        raise SearchError("pobrany plik jest za duży")
    return data


def install(c, *, fetch=fetch, machine=None, sums=None):
    """Download the pinned release, check it, unpack only the program. Under the lock."""
    machine = machine or platform.machine()
    sums = SUMS if sums is None else sums
    if machine not in sums:
        raise SearchError(f"brak wersji agentsview dla procesora {machine}")
    arch, expected = sums[machine]
    if shutil.disk_usage(folder(c)).free < SPACE:
        raise SearchError(f"za mało miejsca na dysku w {folder(c)} (potrzeba 2 GB)")
    try:
        data = fetch(URL.format(v=VERSION, arch=arch))
    except OSError as e:
        raise SearchError(f"nie udało się pobrać agentsview: {e}") from e
    if hashlib.sha256(data).hexdigest() != expected:
        raise SearchError("pobrany agentsview ma inną sumę kontrolną niż zapisana w Hubi; nic nie zainstalowano")
    target = program(c)
    tmp = target.with_name(target.name+".tmp")
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            member = archive.getmember("agentsview")
            if not member.isfile():
                raise SearchError("w archiwum nie ma programu agentsview")
            tmp.unlink(missing_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
            with os.fdopen(fd, "wb") as out:
                shutil.copyfileobj(archive.extractfile(member), out)
        os.replace(tmp, target)
    except (tarfile.TarError, KeyError, OSError) as e:
        raise SearchError(f"nie udało się rozpakować agentsview: {e}") from e
    finally:
        tmp.unlink(missing_ok=True)
    for old in folder(c).glob("agentsview-*"):
        if old != target:
            old.unlink()


# ---- one search

def environment(c, base=None):
    """What agentsview gets: its own folder, no network beyond this host, none of the caller's tokens."""
    base = os.environ if base is None else base
    keep = ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME")
    closed = "http://127.0.0.1:9"
    return {**{k: base[k] for k in keep if k in base}, "HOME": str(c.home),
            "AGENTSVIEW_DATA_DIR": str(folder(c)/"data"), "AGENTSVIEW_DISABLE_UPDATE_CHECK": "1",
            "AGENTSVIEW_TELEMETRY_ENABLED": "0", "HTTP_PROXY": closed, "HTTPS_PROXY": closed, "ALL_PROXY": closed,
            "NO_PROXY": "127.0.0.1,localhost"}


def failure(done):
    text = plain(done.stderr).strip()
    try:
        problem = json.loads(text)
        if problem.get("error") == "not_found":
            return "nie ma takiej rozmowy w spisie"
        text = str(problem["message"])
    except (ValueError, KeyError, AttributeError):
        pass
    return "agentsview: "+(text[-300:] or f"kod {done.returncode}")


class Index:
    """agentsview while one search lasts."""
    def __init__(self, c, patience=120):
        self.c, self.patience, self.env = c, patience, environment(c)

    def __enter__(self):
        argv = [str(program(self.c)), "serve", "--no-browser", "--no-update-check", "--require-auth", "--host", "127.0.0.1", "--port", "0"]
        setpriv = shutil.which("setpriv")
        if setpriv:
            argv = [setpriv, "--pdeathsig", "TERM", "--", *argv]
        self.log = open(folder(self.c)/"serve.log", "wb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW, 0o600))
        try:
            self.server = subprocess.Popen(argv, env=self.env, stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log, umask=0o077)
        except OSError as e:
            self.log.close()
            raise SearchError(f"agentsview się nie uruchomił: {e}") from e
        try:
            end = time.monotonic()+self.patience
            while not self.running():
                if self.server.poll() is not None:
                    raise SearchError(f"agentsview się nie uruchomił; szczegóły: {folder(self.c)/'serve.log'}")
                if time.monotonic() >= end:
                    raise SearchError("agentsview nie odpowiada")
                time.sleep(.05)
            self.ask("source", "sync", timeout=self.patience)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        self.server.terminate()
        try:
            self.server.wait(10)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait()
        self.log.close()

    def running(self):
        """The exit code is 0 also without a server; only the text tells."""
        done = self.call("daemon", "status", timeout=20)
        return done.returncode == 0 and not done.stdout.lstrip().startswith("No ")

    def call(self, *args, timeout=60):
        # NO_DAEMON: the program must never start a server of its own that would stay.
        try:
            return subprocess.run([str(program(self.c)), *args], env={**self.env, "AGENTSVIEW_NO_DAEMON": "1"},
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise SearchError(f"agentsview nie skończył w {timeout:g} s") from e
        except OSError as e:
            raise SearchError(f"agentsview się nie uruchomił: {e}") from e

    def ask(self, *args, timeout=60):
        done = self.call(*args, timeout=timeout)
        if done.returncode:
            raise SearchError(failure(done))
        return done.stdout

    def data(self, key, args, subject):
        """(the items, the cursor of the next page or None)."""
        try:
            answer = json.loads(self.ask(*args, "--json", "--", subject))     # "--": the subject may look like an option
            found = answer[key]
        except (ValueError, KeyError, TypeError) as e:
            raise SearchError("agentsview odpowiedział w nieznanym formacie") from e
        return [x for x in found or [] if isinstance(x, dict)], answer.get("next_cursor") or None


@contextlib.contextmanager
def opened(c):
    if not enabled(c):
        raise SearchError("szukanie jest wyłączone; włącz: hubi search --on")
    if not program(c).is_file():
        raise SearchError("ta wersja Hubi potrzebuje nowszego programu do szukania; pobierz: hubi search --on")
    with locked(c), Index(c) as index:
        yield index


def typed(m):
    """Typed into the session: by the owner, but also by Hubi or another session (`hubi send`)."""
    return m.get("role") == "user" and not m.get("is_system")


def relayed(text):
    """Text that itself says it comes from Hubi or another session."""
    return bool(RELAYED.search(str(text)))


def message(index, m):
    """The whole text of a match: the mark of a relayed message is often outside the snippet."""
    found, _ = index.data("messages", ["session", "messages", "--around", str(m.get("ordinal")), "--before", "0", "--after", "0"],
                          str(m.get("session_id")))
    return next((x.get("content", "") for x in found if x.get("ordinal") == m.get("ordinal")), "")


def spellings(words):
    """The program tells "ż" and "Ż" apart (a-z it does not): the words as given, in small letters, and with
    "Ż" where a word begins."""
    low = words.lower()
    out = {}
    for text in (words, low, " ".join(w[:1].upper()+w[1:] for w in low.split(" "))):
        out.setdefault(re.sub(r"[A-Z]", lambda m: m[0].lower(), text), text)
    return list(out.values())


def matches(index, args, words):
    """(matches of every spelling, each once; whether there were more than looked at)."""
    found, cut = {}, False
    for text in spellings(words):
        more, cursor = index.data("matches", args, text)
        for _ in range(PAGES-1):
            if not cursor:
                break
            page, cursor = index.data("matches", [*args, "--cursor", str(cursor)], text)
            more += page
        cut = cut or bool(cursor)
        for m in more:
            place = (m.get("session_id"), m.get("ordinal"), m.get("snippet"))
            if place not in found or (m.get("matched_words") or 0) > (found[place].get("matched_words") or 0):
                found[place] = m
    return list(found.values()), cut


def find(c, words, *, mine=False, everything=False, repo=None, since=None, count=10):
    """(matches, whether there were more than looked at)."""
    args = ["session", "search", "--limit", "500", "--include-one-shot"]
    args += ["--include-children"] if everything else ["--in", "messages", "--exclude-system"]
    if repo:
        args += ["--project", repo.replace("-", "_")]                # the only sign it changes in a name
    if since:
        args += ["--since", since]
    # What reaches Codex is mostly sent by other sessions, and what starts an automatic one was typed by nobody.
    args += ["--agent", "claude"] if mine else ["--include-automated"]
    with opened(c) as index:
        found, cut = matches(index, args, words)
        # agentsview lists sessions newest first, but each from its oldest message.
        found.sort(key=lambda m: str(m.get("timestamp", "")), reverse=True)
        found.sort(key=lambda m: (words.lower() not in plain(m.get("snippet", "")).lower(), -(m.get("matched_words") or 0)))
        if mine:
            own = (m for m in found if typed(m) and not relayed(m.get("snippet", "")) and not relayed(message(index, m)))
            found = list(itertools.islice(own, count))
    return found[:count], cut


def show(c, spot, around=2):
    match = SPOT.fullmatch(spot)
    if not match:
        raise SearchError("podaj miejsce z wyniku szukania, np. --show b045d859-…:2864")
    args = ["session", "messages"]
    args += ["--around", match[2], "--before", str(around), "--after", str(around)] if match[2] else [
        "--direction", "desc", "--limit", str(2*around+1)]
    with opened(c) as index:
        found, _ = index.data("messages", args, match[1])
    if match[2] and not any(m.get("ordinal") == int(match[2]) for m in found):
        raise SearchError(f"w tej rozmowie nie ma miejsca {match[2]}")
    agent = "codex" if match[1].startswith("codex:") else "claude"
    return [{"agent": agent, **m} for m in sorted(found, key=lambda m: m.get("ordinal", 0))]


# ---- what the owner sees

def who(m):
    if typed(m):
        return "inna sesja albo automat" if relayed(m.get("content") or m.get("snippet", "")) else "wpisane"
    if m.get("role") == "assistant":
        return {"codex": "Codex", "claude": "Claude"}.get(m.get("agent"), plain(m.get("agent") or "agent"))
    return "system"


def when(stamp):
    """The host's clock may be UTC; Hubi speaks Polish time everywhere."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/Warsaw")).strftime("%d.%m.%Y %H:%M")
    except Exception:  # noqa: BLE001 - a display detail; a host may have no time zone database
        return "?"


def lines(found):
    for m in found:
        place = plain(m.get("display_name") or m.get("project") or "?").replace("\n", " ")
        yield f"{when(m.get('timestamp'))}  {who(m)}  {place[:60]}  {plain(m.get('session_id'))}:{m.get('ordinal')}"
        yield "    "+" ".join(plain(m.get("snippet", "")).split())


def conversation(found, spot="", longest=2000):
    """The place asked for in full, what is around it cut short."""
    asked = spot.rpartition(":")[2]
    for m in found:
        text = plain(m.get("content", "")).strip()
        if len(text) > longest and str(m.get("ordinal")) != asked:
            text = text[:longest]+f"\n… (jeszcze {len(text)-longest} znaków)"
        yield f"── {when(m.get('timestamp'))}  {who(m)}  [{m.get('ordinal')}]"
        yield text or "(bez tekstu)"


def switch(c, on, say=print, *, install=install):
    if on:
        with locked(c):
            if not program(c).is_file():
                say(f"Pobieram agentsview {VERSION}…")
                install(c)
            say("Buduję spis rozmów (pierwszy raz do kilku minut)…")
            with Index(c, patience=1800):
                pass
        say("Szukanie włączone: hubi search \"słowa\". Sesje Claude dowiedzą się o nim przy następnym starcie.")
        return
    if folder(c).is_dir():
        with locked(c):
            shutil.rmtree(folder(c))
    say("Szukanie wyłączone, spis usunięty. Same rozmowy zostały.")
