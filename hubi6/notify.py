"""A push to the owner's phone (ntfy) when a session needs their answer.

Two ways in: `hubi notify -m "…"`, which an agent runs when it cannot go on
without the owner, and this file as a Claude Code hook, for the moment Claude
opens a question or permission dialog.

Settings are in ~/.config/hubi6/ntfy.toml (url, topic), a file of its own: an
older Hubi rejects unknown keys in config.toml, and going back must stay
possible. The access token is the only content of ~/.config/hubi6/ntfy.token
(mode 0600) and is never printed. Without that file nothing is sent, unless
ntfy.toml says token = "none": the owner's server raises an alarm at every
unauthorised try. For the same reason a refusal silences every session for an
hour, or until the owner changes one of the two files.

Standard library only; as a hook it runs with -I, prints nothing and always
exits 0: a phone out of reach must never hold up or change a session.
"""
import base64
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 8
TEXT_LIMIT = 500
PRESENT_SEC = 25        # hubi notify: typed in this session less than this ago, the owner sees the question
QUIET_SEC = 60          # a dialog: wait until no key came for this long, then push if it is still open
HOOK_MAX_SEC = 840      # the hook gives up before Claude's own timeout for it (services: 900)
REFUSED_SEC = 3600      # after 401, 403 or 404 nobody tries again for this long
PAIR_SEC = 15           # a question raises PreToolUse and, 6 s later, a permission_prompt (Claude Code 2.1.358)
SAME_SEC = 60           # the same question from one session this soon is the same matter
TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")


class NotifyError(Exception):
    """Polish text for the owner or the agent; never holds the token."""


class Settings:
    def __init__(self, url, topic, token="", mark=None, changed=0):
        self.url, self.topic, self.token = url, topic, token
        self.mark, self.changed = mark, changed     # the note of a refusal; when the owner last changed the settings


def load(base, state=None):
    """The settings, None when ntfy is not set up, NotifyError when they are wrong.

    state: Hubi's state folder, where a refusal is noted for every session."""
    base = Path(base)
    path = base/"ntfy.toml"
    if not path.exists():
        return None
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise NotifyError(f"nie da się odczytać {path}: {type(e).__name__}") from e
    url, topic = data.get("url"), data.get("topic")
    parts = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    if (set(data)-{"url", "topic", "token"} or data.get("token", "none") != "none" or not parts or parts.scheme not in ("https", "http") or not parts.hostname
            or parts.username or parts.query or not isinstance(topic, str) or not TOPIC.fullmatch(topic)):
        raise NotifyError(f"{path}: potrzebne są url (https://…) i topic (litery, cyfry, _ i -), bez tokenu dodatkowo token = \"none\"")
    token, secret = "", base/"ntfy.token"
    changed = path.stat().st_mtime
    if not secret.exists() and "token" not in data:
        raise NotifyError(f"brak tokenu: wpisz go do {secret} (prawa 0600)")
    if secret.exists():
        changed = max(changed, secret.stat().st_mtime)
        info = secret.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise NotifyError(f"{secret} musi należeć do Ciebie i mieć prawa 0600")
        try:
            token = secret.read_text(encoding="utf-8").strip()
        except (OSError, ValueError) as e:
            raise NotifyError(f"nie da się odczytać {secret}: {type(e).__name__}") from None
        if not token:
            raise NotifyError(f"{secret} jest pusty: wpisz token albo usuń plik")
        if not token.isascii() or not token.isprintable() or " " in token:
            raise NotifyError(f"{secret}: token ma być jedną linią bez spacji")
        if token and parts.scheme != "https":
            raise NotifyError("token wysyłam tylko przez https")
    return Settings(url.rstrip("/")+"/", topic, token, Path(state)/"ntfy-refused" if state else None, changed)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Cloudflare Access answers with a redirect to its login page: that is a refusal, not a delivery."""
    def redirect_request(self, *args, **kwargs):
        return None


def clean(text, limit=TEXT_LIMIT):
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= limit else text[:limit-1]+"…"


def send(settings, title, text, opener=None, click=None):
    """Deliver one message; returns only after ntfy confirmed it.

    Posted to the topic's own address, not as JSON to the server's root: a proxy
    in front of ntfy may let through the topic alone (the owner's does)."""
    if settings.mark:
        with contextlib.suppress(OSError):
            refused = settings.mark.stat().st_mtime
            if refused > settings.changed and 0 <= time.time()-refused < REFUSED_SEC:
                raise NotifyError("serwer ntfy niedawno odmówił; kolejna próba najwcześniej godzinę po odmowie albo po zmianie ustawień")
    title = base64.b64encode(clean(title, 100).encode()).decode()      # ntfy decodes RFC 2047 in headers
    request = urllib.request.Request(settings.url+settings.topic, data=clean(text).encode(), headers={
        "Content-Type": "text/plain; charset=utf-8", "Title": f"=?UTF-8?B?{title}?=", "Tags": "question", "Priority": "4"})
    if click:
        request.add_header("Click", click)
    if settings.token:
        request.add_header("Authorization", "Bearer "+settings.token)
    opener = opener or urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(request, timeout=TIMEOUT) as answer:
            data = json.loads(answer.read(65536))
    except urllib.error.HTTPError as e:
        why = {401: "wymaga logowania (token)", 403: "odmawia dostępu do tematu",
               404: "nie zna tego tematu albo wymaga tokenu"}.get(e.code)
        if 300 <= e.code < 400:
            why = "przekierowuje na logowanie (Cloudflare Access?)"
        if settings.mark and e.code in (401, 403, 404):
            with contextlib.suppress(OSError):
                settings.mark.touch(mode=0o600)
        raise NotifyError(f"ntfy {why or 'odpowiada błędem'} [{e.code}]") from None
    except (OSError, ValueError) as e:
        reason = getattr(e, "reason", e)
        raise NotifyError(f"brak połączenia z ntfy ({type(reason).__name__})") from None
    if not isinstance(data, dict) or not data.get("id"):
        raise NotifyError("ntfy nie potwierdziło wiadomości")


def is_copy(env, proc="/proc", pid=None):
    """Whether this runs under another Claude than the one Hubi started (a /fork copy keeps its HUBI6_*).

    The nearest process named claude decides; unknown counts as the original."""
    pid = os.getpid() if pid is None else pid
    for _ in range(30):
        try:
            stat_line = Path(proc, str(pid), "stat").read_text()
            name, parent = stat_line[stat_line.index("(")+1:stat_line.rindex(")")], stat_line[stat_line.rindex(")")+2:].split()[1]
        except (OSError, ValueError, IndexError):
            return False
        if str(pid) == env.get("HUBI6_PID"):
            return False
        if name == "claude":
            return True
        pid = int(parent)
        if pid <= 1:
            return False
    return False


def who(env, copy=False):
    """"praca-master", "codex praca-wykonawca", "kopia praca-master", or "Hubi" outside a session."""
    repo, name, kind = env.get("HUBI6_REPO"), env.get("HUBI6_NAME"), env.get("HUBI6_TYPE")
    if not repo or not name:
        return "Hubi"
    home = os.path.expanduser("~")
    label = f"{'home' if repo == home else Path(repo).name}-{name}"
    label = label if kind == "claude" else f"{kind} {label}"
    return "kopia "+label if copy else label


def conversation_link(env, copy=False):
    """Where the owner can answer this very session from the phone, None without Remote Control.

    Claude notes its bridge in the session file; opening the link needs the owner's own login."""
    base = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home()/".claude")
    try:
        data = json.loads((base/"sessions"/f"{int(env['HUBI6_PID'])}.json").read_text())
        bridge = data.get("bridgeSessionId")
    except (OSError, ValueError, KeyError, AttributeError):
        return None
    return f"https://claude.ai/code/{bridge}" if not copy and isinstance(bridge, str) and re.fullmatch(r"session_[A-Za-z0-9]+", bridge) else None


def last_key(env, run=subprocess.run):
    """When someone last typed in this very session (or entered it), 0 when it is unknown.

    session_activity moves with keys, not with output, and unlike a client's
    own time it stays after the owner detached.

    A session does not have TMUX in its environment; its pane is the one whose
    process is HUBI6_PID (the worker execs the agent). Read-only, -N: never
    starts a server."""
    tmux = ["tmux", "-N", "-S", f"/run/user/{os.getuid()}/hubi6/tmux.sock"]
    clean_env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}

    pid = env.get("HUBI6_PID", "")
    if not pid.isdecimal():
        return 0
    try:
        out = run([*tmux, "list-panes", "-a", "-F", "#{pane_pid} #{session_activity}"],
                  capture_output=True, text=True, timeout=3, env=clean_env).stdout
        return int(dict(line.split(" ", 1) for line in out.splitlines()).get(pid, 0))
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def owner_present(env, now=None, run=subprocess.run):
    return (time.time() if now is None else now)-last_key(env, run) < PRESENT_SEC


def still_open(env):
    """Whether this session's Claude still waits on a dialog; unknown counts as yes: better one push too many."""
    base = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home()/".claude")
    try:
        return json.loads((base/"sessions"/f"{int(env['HUBI6_PID'])}.json").read_text()).get("status", "waiting") == "waiting"
    except (OSError, ValueError, KeyError, AttributeError):
        return True


def unanswered(env, typed=last_key, is_open=still_open, clock=time.time, sleep=time.sleep):
    """True at once when nobody is typing in this session. Otherwise wait until the
    keys stop for QUIET_SEC: an owner who gave a task and put the phone away
    must still hear of the question, one who answers must not."""
    end, waited = clock()+HOOK_MAX_SEC, False
    while True:
        quiet = clock()-typed(env)
        if quiet >= QUIET_SEC:
            return not waited or is_open(env)
        if waited and not is_open(env):
            return False
        if clock() >= end:
            return True
        waited = True
        sleep(min(5, max(1, QUIET_SEC-quiet)))


def deliver_once(folder, label, kind, text, asked, deliver):
    """Deliver unless this session already pushed this matter. Noted only after a
    success, under a lock, so the second event of a dialog retries a failed first."""
    path = Path(folder)/("ntfy-"+re.sub(r"[^A-Za-z0-9_-]", "_", label))
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            last = json.loads(f.read())
            gap, last_kind, last_text = asked-last["asked"], last["kind"], last["text"]
        except (ValueError, KeyError, TypeError):
            gap, last_kind, last_text = float("inf"), "", ""
        # A permission's text is always the same, so it says nothing about being the same matter.
        same = kind != "permission" and text == last_text and abs(gap) < SAME_SEC
        echo = (last_kind, kind) == ("question", "permission") and 0 <= gap < PAIR_SEC
        if same or echo:
            return False
        deliver()
        f.seek(0)
        f.truncate()
        json.dump({"asked": asked, "kind": kind, "text": text}, f)
    return True


def question(event):
    """(kind, text) a hook event asks the owner; text "" for none."""
    if event.get("agent_id"):
        return "", ""
    if event.get("hook_event_name") == "PreToolUse" and event.get("tool_name") == "AskUserQuestion":
        asked = (event.get("tool_input") or {}).get("questions") or []
        return "question", " / ".join(q["question"] for q in asked if isinstance(q, dict) and isinstance(q.get("question"), str))
    if event.get("hook_event_name") == "Notification":
        if event.get("notification_type") == "permission_prompt":
            return "permission", "Claude czeka na Twoją zgodę"    # Claude's own text names neither tool nor command
        if event.get("notification_type") == "elicitation_dialog":
            return "dialog", event.get("message") or "Claude czeka na Twoją odpowiedź"
    return "", ""


def hook(argv, stdin, env, deliver=send, wait=unanswered, copy=is_copy):
    """--config <dir> --state <dir>. Never raises, never prints."""
    try:
        asked = time.time()
        opts = dict(zip(argv[::2], argv[1::2]))
        event = json.loads(stdin.read() or "{}")
        kind, text = question(event) if env.get("CLAUDE_CODE_ENTRYPOINT", "cli") == "cli" else ("", "")
        settings = load(opts["--config"], opts["--state"]) if text else None
        if settings:
            copied = copy(env)
            # Keys and status belong to the original's window, they say nothing about a copy.
            if copied or wait(env):
                label = who(env, copied)
                deliver_once(opts["--state"], label, kind, text, asked, lambda: deliver(settings, f"{label} pyta", text, click=conversation_link(env, copied)))
    except Exception:  # noqa: BLE001 - see the module text
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(hook(sys.argv[1:], sys.stdin, os.environ))
