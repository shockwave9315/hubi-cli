"""After a host restart Claude sessions wait until the services they need answer.

Claude Code connects to its MCP servers when it starts. It retries a refused
connection or a timeout three times, a few seconds in all, and a 404 never
(checked on 2.1.358 and in its documentation). Home Assistant on the same host
answers 404 on its MCP address for a while after its web server is up, so every
session that came back faster stayed without it until somebody reconnected it
by hand (26.12.2026, all ten).

The addresses are in config_base/restore.toml, not in config.toml: an older
Hubi refuses keys it does not know, and the way back must not depend on them.

    wait_for = ["http://192.168.1.10:8123/api/mcp"]
    limit = 180
    settle = 30

Hubi sends a plain GET, never a POST and never a token. No connection, 404 and
5xx mean "not yet"; anything else, 401 and 405 too, means the address is served.
Served is not complete: Home Assistant registers the address before it loads
the integrations whose tools it offers, and does not announce later ones. That
cannot be seen without a token, so the address must answer for `settle` seconds
in a row before the sessions start. Only a host that has been up for a while,
where `hubi restore now` is typed by hand, skips that when all answer at once.
Whatever happens, the sessions start when the limit is over.
"""
import contextlib
import http.client
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

from .config import positive_number
from .core.model import HubiError
from .notify import NoRedirect
from .storage import atomic_json, private_json

LIMIT = 180
PROBE_TIMEOUT = 3
PAUSE = 2
SETTLE = 30
FRESH = 600                 # so long after the host's start a service may still be loading
SHOW_LATE_FOR = 3600


class FileError(HubiError):
    """Polish already: what is wrong with restore.toml."""


class Settings:
    def __init__(self, urls=(), limit=LIMIT, settle=SETTLE):
        self.urls, self.limit, self.settle = list(urls), limit, settle


REFUSED = "refused"


def path(c):
    return c.config_base/"restore.toml"


def note(c):
    return c.state_base/"restore-wait.json"


def load(c):
    """Settings; no file means no addresses and no waiting. FileError when the file is wrong."""
    p = path(c)
    try:
        data = tomllib.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Settings()
    except (OSError, ValueError) as e:
        raise FileError(f"nie da się odczytać {p}: {type(e).__name__}") from e
    urls = data.get("wait_for", [])
    if set(data)-{"wait_for", "limit", "settle"} or not isinstance(urls, list) or len(urls) > 10 or not all(served(u) for u in urls):
        raise FileError(f"{p}: potrzebne jest wait_for = [\"http://adres:port/ścieżka\", …], najwyżej 10, bez hasła i bez „?”; dodatkowo limit i settle w sekundach")
    try:
        return Settings(urls, positive_number(data.get("limit", LIMIT), "limit"), positive_number(data.get("settle", SETTLE), "settle"))
    except HubiError as e:
        raise FileError(f"{p}: limit i settle mają być liczbą sekund większą od zera") from e


def served(url):
    """Whether Hubi may ask this address: http(s) with a host and nothing secret in it."""
    if not isinstance(url, str) or not url.isascii() or not url.isprintable() or " " in url:
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        parts.port                                      # raises for a port that is not a number
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and "@" not in parts.netloc and not parts.query and not parts.fragment


def names(urls):
    return ", ".join(dict.fromkeys(urllib.parse.urlsplit(u).netloc for u in urls))


def hour(ts):
    from .codex_update import when
    return when(ts)[-5:]


def uptime():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0                                      # unknown: wait rather than start too early


def ready(url, opener=None):
    """True, False, or REFUSED: served, but every question counts there as a failed login, so it is not asked again."""
    # Services of the owner's own network: a proxy from the environment would answer in their place.
    opener = opener or urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "hubi"}), timeout=PROBE_TIMEOUT):
            return True
    except urllib.error.HTTPError as e:
        e.close()
        return REFUSED if e.code in (401, 403) else e.code != 404 and e.code < 500
    except (OSError, ValueError, http.client.HTTPException):
        return False


def wait(c, settings, *, probe=ready, sleep=time.sleep, clock=time.monotonic, say=print, up=uptime):
    """Return the addresses that still do not answer at the limit; [] when all do."""
    urls, limit = settings.urls, settings.limit
    end, since = clock()+limit, None
    refused = set()

    def look():
        out = []
        for u in urls:
            answer = u in refused or probe(u)
            if answer == REFUSED:
                refused.add(u)
            if not answer:
                out.append(u)
        return out
    missing = look()
    if not missing and up() >= FRESH:
        forget(c)                                       # what a restore before this one missed is there now
        return []
    say(f"czekam na {names(missing)}, najwyżej {limit:g} s; potem wrócą sesje Claude" if missing else
        f"{names(urls)} odpowiada, ale host dopiero wstał: czekam jeszcze {min(limit, settings.settle):g} s; potem wrócą sesje Claude")
    remember(c, {"waiting": names(missing or urls), "until": time.time()+limit})
    while clock() < end:
        since = None if missing else clock() if since is None else since
        if since is not None and clock()-since >= settings.settle:
            break
        sleep(PAUSE)
        missing = look()
    if missing:
        say(f"UWAGA: {names(missing)} nie odpowiada po {limit:g} s; sesje Claude wracają mimo to. "
            "Gdy zabraknie im narzędzi: w sesji /mcp, wybierz serwer i Reconnect")
        remember(c, {"late": names(missing), "at": time.time()})
    else:
        say("usługi odpowiadają")
        forget(c)
    return missing


def forget(c):
    with contextlib.suppress(OSError):
        note(c).unlink(missing_ok=True)


def remember(c, data):
    """For the menu only; a full disk must not keep the sessions from coming back."""
    with contextlib.suppress(OSError, HubiError):
        c.prepare()
        atomic_json(note(c), data)


def summary(c, now=None):
    """(style, Polish line) for the menu and `hubi list`, or None when there is nothing to say."""
    now = time.time() if now is None else now
    try:
        data = private_json(note(c))
        if data.get("waiting") and now < data["until"]+30:      # a little for the starts themselves
            return "warn", f"sesje czekają po restarcie na {data['waiting']}, najwyżej do {hour(data['until'])}; uruchomione teraz mogą nie mieć narzędzi stamtąd"
        if data.get("late") and 0 <= now-data["at"] < SHOW_LATE_FOR:
            return "warn", f"wróciły bez {data['late']}; gdy brakuje narzędzi: /mcp w sesji i Reconnect"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, HubiError):
        pass
    return None
