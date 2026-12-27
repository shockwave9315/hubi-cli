"""Settings that keep Claude's sessions light: less of the plan's limit goes on reading the same text again.

Claude sends the whole conversation with every step. Measured on the owner's
sessions (19-26.12.2026), 55 % of the usage was that re-reading: conversations
grew to 367k tokens before Claude Code summarised them, and every one started
with about 40k tokens of descriptions, most of them for tools nobody used.

Hubi passes these settings with --settings at each start, so they hold only in
its sessions; ~/.claude/settings.json is not touched. ~/.config/hubi6/lekko.toml
changes them. A file of its own, like restore.toml: an older Hubi refuses
unknown keys in config.toml, and a rollback would break on it.

- window: Claude Code summarises the conversation about 33k tokens before it.
- background_summary: with it the summary is written before it is needed. That
  leaves about 106k tokens after it instead of 62k, and whether such a summary
  follows the PreCompact instructions (role_hook) is not documented.
- descriptions: how many characters of each skill's description Claude sees.
  Every skill stays and works.
- connectors: false turns off the claude.ai connectors (Docs, Fleets, Gmail,
  Calendar, Drive). They stay on by default: whoever uses them must not lose them.
  Memory, artifacts and the owner's own MCP servers are not connectors.
- plugins: a plugin that loads only in a repository with the given file.
- model, effort: for every session, or in [sessions."NAME"] for some, * allowed.
  Unset, Claude keeps the owner's own choice from /model and /effort.
"""
from fnmatch import fnmatchcase
from pathlib import Path
import re
import tomllib

NAME = "lekko.toml"
DEFAULTS = {"enabled": True, "window": 280_000, "background_summary": False, "descriptions": 100, "connectors": True,
            "model": "", "effort": "", "sessions": {},
            "plugins": {"dart-flutter@dart-flutter": "pubspec.yaml"}}
SMALLEST = 100_000                                     # Claude Code takes no smaller window

EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]*")


class FileError(Exception):
    pass


def load(config_base):
    """The owner's settings over the defaults. FileError when the file is wrong."""
    path = Path(config_base)/NAME
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return dict(DEFAULTS)
    except (OSError, ValueError) as e:
        raise FileError(f"{path}: {e}") from e
    unknown = sorted(set(data)-set(DEFAULTS))
    if unknown:
        raise FileError(f"{path}: nieznane ustawienie {', '.join(unknown)}")
    for key in ("enabled", "background_summary", "connectors"):
        if type(data.get(key, True)) is not bool:
            raise FileError(f"{path}: {key} to true albo false")
    for key, least in (("window", SMALLEST), ("descriptions", 1)):
        if key in data and (type(data[key]) is not int or data[key] < least):
            raise FileError(f"{path}: {key} to liczba całkowita, najmniej {least}")
    plugins = data.get("plugins", {})
    if not isinstance(plugins, dict) or any(not isinstance(v, str) or not v or "/" in v for v in plugins.values()):
        raise FileError(f"{path}: plugins to pary „wtyczka” = „nazwa pliku”")
    sessions = data.get("sessions", {})
    if not isinstance(sessions, dict) or any(not isinstance(s, dict) or set(s)-{"model", "effort"} for s in sessions.values()):
        raise FileError(f"{path}: w [sessions.\"nazwa\"] może być tylko model i effort")
    for s in (data, *sessions.values()):
        if not isinstance(s.get("model", ""), str) or s.get("model") and not MODEL.fullmatch(s["model"]):
            raise FileError(f"{path}: model to nazwa, np. \"sonnet\"")
        if s.get("effort", "") not in ("", *EFFORTS):
            raise FileError(f"{path}: effort to {', '.join(EFFORTS)}")
    return {**DEFAULTS, **data}


def forgiving(config_base):
    """A wrong file means the defaults: it must never stop a start."""
    try:
        return load(config_base)
    except Exception:  # noqa: BLE001 - also what tomllib raises on absurd nesting
        return dict(DEFAULTS)


def flags(config_base, name):
    """Claude's options for the session of this name. Of several matching sections the later in the file wins."""
    s = forgiving(config_base)
    if not s["enabled"]:
        return []
    chosen = {"model": s["model"], "effort": s["effort"]}
    for pattern, own in s["sessions"].items():
        if fnmatchcase(name, pattern):
            chosen.update(own)
    return [x for key in ("model", "effort") if chosen[key] for x in ("--"+key, chosen[key])]


def has_file(repo, name):
    """Whether the repository has this file at the top or one folder down."""
    repo = Path(repo)
    try:
        return (repo/name).is_file() or any(p.is_file() for p in repo.glob("*/"+name))
    except OSError:
        return True                                    # cannot tell: leave the plugin on


def settings(config_base, repo):
    """What to add to Claude's --settings."""
    s = forgiving(config_base)
    if not s["enabled"]:
        return {}
    found = {"autoCompactWindow": s["window"], "precomputeCompactionEnabled": s["background_summary"],
             "skillListingMaxDescChars": s["descriptions"]}
    if not s["connectors"]:
        found["disableClaudeAiConnectors"] = True
    off = {plugin: False for plugin, name in s["plugins"].items() if not has_file(repo, name)}
    if off:
        found["enabledPlugins"] = off
    return found


def summary(config_base):
    """One line for `hubi list`, only when the owner's file is wrong."""
    try:
        load(config_base)
    except Exception as e:  # noqa: BLE001 - `hubi list` must go on
        return f"Lekkie sesje: błąd w pliku, działają ustawienia domyślne ({e})"
    return ""
