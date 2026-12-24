"""A push to the owner's phone (ntfy) when a session needs their answer.

Two ways in: `hubi notify -m "…"`, which an agent runs when it cannot go on
without the owner, and this file as a Claude Code hook, for the moment Claude
opens a question or permission dialog.

Settings are in ~/.config/hubi6/ntfy.toml (url, topic), a file of its own: an
older Hubi rejects unknown keys in config.toml, and going back must stay
possible. An access token, if the server wants one, is the only content of
~/.config/hubi6/ntfy.token (mode 0600). It is never printed.

Standard library only; as a hook it runs with -I, prints nothing and always
exits 0: a phone out of reach must never hold up or change a session.
"""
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
PRESENT_SEC = 120       # typed in this session less than this ago: the owner sees the question
HOOK_GAP_SEC = 60       # one dialog may raise two hook events
TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")


class NotifyError(Exception):
    """Polish text for the owner or the agent; never holds the token."""


class Settings:
    def __init__(self, url, topic, token=""):
        self.url, self.topic, self.token = url, topic, token


def load(base):
    """The settings, None when ntfy is not set up, NotifyError when they are wrong."""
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
    if (set(data)-{"url", "topic"} or not parts or parts.scheme not in ("https", "http") or not parts.hostname
            or parts.username or parts.query or not isinstance(topic, str) or not TOPIC.fullmatch(topic)):
        raise NotifyError(f"{path}: potrzebne są tylko url (https://…) i topic (litery, cyfry, _ i -)")
    token, secret = "", base/"ntfy.token"
    if secret.exists():
        info = secret.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise NotifyError(f"{secret} musi należeć do Ciebie i mieć prawa 0600")
        token = secret.read_text().strip()
        if not token.isascii() or not token.isprintable() or " " in token:
            raise NotifyError(f"{secret}: token ma być jedną linią bez spacji")
        if token and parts.scheme != "https":
            raise NotifyError("token wysyłam tylko przez https")
    return Settings(url.rstrip("/")+"/", topic, token)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Cloudflare Access answers with a redirect to its login page: that is a refusal, not a delivery."""
    def redirect_request(self, *args, **kwargs):
        return None


def clean(text, limit=TEXT_LIMIT):
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= limit else text[:limit-1]+"…"


def send(settings, title, text, opener=None):
    """Deliver one message; returns only after ntfy confirmed it."""
    body = json.dumps({"topic": settings.topic, "title": clean(title, 100), "message": clean(text),
                       "tags": ["question"], "priority": 4}).encode()
    request = urllib.request.Request(settings.url, data=body, headers={"Content-Type": "application/json"})
    if settings.token:
        request.add_header("Authorization", "Bearer "+settings.token)
    opener = opener or urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(request, timeout=TIMEOUT) as answer:
            data = json.loads(answer.read(65536))
    except urllib.error.HTTPError as e:
        why = {401: "wymaga logowania (token)", 403: "odmawia dostępu do tematu"}.get(e.code)
        if 300 <= e.code < 400:
            why = "przekierowuje na logowanie (Cloudflare Access?)"
        raise NotifyError(f"ntfy {why or 'odpowiada błędem'} [{e.code}]") from None
    except (OSError, ValueError) as e:
        reason = getattr(e, "reason", e)
        raise NotifyError(f"brak połączenia z ntfy ({type(reason).__name__})") from None
    if not isinstance(data, dict) or not data.get("id"):
        raise NotifyError("ntfy nie potwierdziło wiadomości")


def who(env):
    """"praca-master", "codex praca-wykonawca", or "Hubi" outside a session."""
    repo, name, kind = env.get("HUBI6_REPO"), env.get("HUBI6_NAME"), env.get("HUBI6_TYPE")
    if not repo or not name:
        return "Hubi"
    home = os.path.expanduser("~")
    label = f"{'home' if repo == home else Path(repo).name}-{name}"
    return label if kind == "claude" else f"{kind} {label}"


def owner_present(env, now=None, run=subprocess.run):
    """Whether someone typed in this very session a moment ago. Unknown counts as no.

    A session does not have TMUX in its environment; its pane is the one whose
    process is HUBI6_PID (the worker execs the agent). Read-only, -N: never
    starts a server."""
    tmux = ["tmux", "-N", "-S", f"/run/user/{os.getuid()}/hubi6/tmux.sock"]
    clean_env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}

    def ask(*args):
        return run([*tmux, *args], capture_output=True, text=True, timeout=3, env=clean_env).stdout

    pid = env.get("HUBI6_PID", "")
    if not pid.isdecimal():
        return False
    try:
        panes = dict(line.split(" ", 1) for line in ask("list-panes", "-a", "-F", "#{pane_pid} #{session_name}").splitlines())
        if pid not in panes:
            return False
        typed = [int(x) for x in ask("list-clients", "-t", "="+panes[pid], "-F", "#{client_activity}").split()]
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return (time.time() if now is None else now)-max(typed, default=0) < PRESENT_SEC


def recently(folder, label, now=None):
    """Whether this session's hook already pushed within HOOK_GAP_SEC; marks this one."""
    now = time.time() if now is None else now
    mark = Path(folder)/("ntfy-"+re.sub(r"[^A-Za-z0-9_-]", "_", label))
    try:
        if 0 <= now-mark.stat().st_mtime < HOOK_GAP_SEC:
            return True
    except OSError:
        pass
    try:
        mark.touch(mode=0o600)
        os.utime(mark, (now, now))
    except OSError:
        pass
    return False


def question(event):
    """What a hook event asks the owner, or ''."""
    if event.get("agent_id"):
        return ""
    if event.get("hook_event_name") == "PreToolUse" and event.get("tool_name") == "AskUserQuestion":
        asked = (event.get("tool_input") or {}).get("questions") or []
        return " / ".join(q["question"] for q in asked if isinstance(q, dict) and isinstance(q.get("question"), str))
    if event.get("hook_event_name") == "Notification" and event.get("notification_type") in ("permission_prompt", "elicitation_dialog"):
        return event.get("message") or "Claude czeka na Twoją decyzję"
    return ""


def hook(argv, stdin, env, deliver=send, present=owner_present):
    """--config <dir> --state <dir>. Never raises, never prints."""
    try:
        opts = dict(zip(argv[::2], argv[1::2]))
        event = json.loads(stdin.read() or "{}")
        text = question(event) if env.get("CLAUDE_CODE_ENTRYPOINT", "cli") == "cli" else ""
        settings = load(opts["--config"]) if text else None
        if settings and not present(env) and not recently(opts["--state"], who(env)):
            deliver(settings, f"{who(env)} pyta", text)
    except Exception:  # noqa: BLE001 - see the module text
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(hook(sys.argv[1:], sys.stdin, os.environ))
