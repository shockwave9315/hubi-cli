"""`hubi usage`: which session used how much of the plan, and on what.

Claude Code writes the token counts of every step into its transcripts. Anthropic
does not say how a plan counts them, so Hubi weighs them with the API price list:
good for comparing sessions and changes, not a bill and not a percentage of the limit.

Only reads ~/.claude/projects; nothing is stored and nothing leaves the host.
"""
from collections import defaultdict
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import time

from .search import plain

PRICED = "27.12.2026"
# USD per million tokens: input, cache write for 5 min, for 1 h, cache read, output. platform.claude.com, pricing.
PRICES = {"claude-opus-5-6": (4, 5, 8, .2, 20), "claude-opus-5-5": (4, 5, 8, .2, 20), "claude-opus-5": (5, 6.25, 10, .5, 25),
          "claude-opus-4": (5, 6.25, 10, .5, 25),
          "claude-sonnet-5-6": (2, 2.5, 4, .1, 10), "claude-sonnet-5-5": (2, 2.5, 4, .1, 10), "claude-sonnet-5": (2, 2.5, 4, .2, 10),
          "claude-sonnet-4": (3, 3.75, 6, .3, 15), "claude-haiku-5-5": (.1, .125, .2, .01, .5), "claude-haiku-4-5": (1, 1.25, 2, .1, 5),
          "claude-fable-5-2": (8, 10, 16, .2, 40), "claude-fable-5-1": (10, 12.5, 20, .25, 50), "claude-fable-5": (10, 12.5, 20, 1, 50)}
HAIKU_LARGE = (.5, .625, 1, .05, 2.5)                  # Haiku 5.5 above 100k tokens in the prompt
PARTS = ("nowa treść", "ponowne czytanie", "odpowiedzi")
PAUSE = 3600                                           # Claude keeps a conversation ready to read again for an hour


def price(model, context):
    """The longest known name that begins the model's; None when Hubi does not know it."""
    name = max((k for k in PRICES if model == k or model.startswith(k+"-") or model.startswith(k+"[")), key=len, default=None)
    if name == "claude-haiku-5-5" and context > 100_000:
        return HAIKU_LARGE
    return PRICES.get(name)


def number(value):
    return value if type(value) is int and value > 0 else 0


def step(entry):
    """(message id, time, model, tokens by kind) of one answer, or None."""
    message = entry.get("message")
    if entry.get("type") != "assistant" or not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
        return None
    u, model = message["usage"], str(message.get("model") or "?")
    try:
        at = datetime.fromisoformat(str(entry.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    made = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
    short, total = number(made.get("ephemeral_5m_input_tokens")), number(u.get("cache_creation_input_tokens"))
    tokens = (number(u.get("input_tokens")), short, max(total-short, 0), number(u.get("cache_read_input_tokens")), number(u.get("output_tokens")))
    if model == "<synthetic>" or not any(tokens):
        return None
    return str(message.get("id")), at, model, tokens


def read(path):
    """The title and the steps of one transcript. A step is written several times while it grows: the last counts."""
    title, steps = "", {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                named = '"custom-title"' in line
                if not named and '"usage"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue                           # a line Claude is writing right now
                if not isinstance(entry, dict):
                    continue
                if named and entry.get("type") == "custom-title":
                    title = str(entry.get("customTitle") or title)
                found = step(entry)
                if found:
                    steps[found[0]] = found
    except OSError:
        pass
    return title, sorted(steps.values(), key=lambda s: s[1])


def collect(base, since):
    """Everything used after `since`, by session. Helpers (subagents) count to the session that started them."""
    base, seen, unknown = Path(base), set(), defaultdict(int)
    rows = {}
    files = sorted(p for p in base.glob("*/**/*.jsonl"))
    for path in files:
        try:
            if path.stat().st_mtime < since:
                continue
        except OSError:
            continue
        parts = path.relative_to(base).parts
        helper = len(parts) > 2
        key = (parts[0], parts[1] if helper else path.stem)
        title, steps = read(path)
        row = rows.setdefault(key, {"name": "", "project": parts[0], "parts": [0.0]*3, "helpers": 0.0, "returns": 0.0,
                                    "steps": 0, "context": 0, "models": defaultdict(float), "days": defaultdict(float)})
        if title and not helper:
            row["name"] = title
        before = None
        for ident, at, model, tokens in steps:
            context = sum(tokens[:4])
            pause, before = before is not None and at-before > PAUSE, at
            if at < since or ident in seen:
                continue
            seen.add(ident)                            # a resumed or copied conversation repeats old steps
            rates = price(model, context)
            if rates is None:
                unknown[model] += 1
                continue
            cost = [t*r/1e6 for t, r in zip(tokens, rates)]
            new, again, out = cost[0]+cost[1]+cost[2], cost[3], cost[4]
            for i, x in enumerate((new, again, out)):
                row["parts"][i] += x
            total = new+again+out
            row["models"][model] += total
            row["days"][time.strftime("%Y-%m-%d", time.localtime(at))] += total
            if helper:
                row["helpers"] += total
                continue
            row["steps"] += 1
            row["context"] += context
            if pause and tokens[2]+tokens[1] > context/2:
                row["returns"] += new
    found = [dict(r, models=dict(r["models"]), days=dict(r["days"]), session=key[1], cost=sum(r["parts"]))
             for key, r in rows.items() if sum(r["parts"])]
    return sorted(found, key=lambda r: -r["cost"]), dict(unknown)


def merged(rows):
    """One row per session name: after /clear the same Hubi session goes on in a new conversation."""
    out = {}
    for r in rows:
        name = r["name"] or r["project"].lstrip("-")
        m = out.setdefault(name, {"name": name, "parts": [0.0]*3, "helpers": 0.0, "returns": 0.0, "steps": 0, "context": 0, "cost": 0.0,
                                  "models": defaultdict(float)})
        for k in ("helpers", "returns", "steps", "context", "cost"):
            m[k] += r[k]
        m["parts"] = [a+b for a, b in zip(m["parts"], r["parts"])]
        for model, x in r["models"].items():
            m["models"][model] += x
    return sorted(out.values(), key=lambda r: -r["cost"])


def share(x, total):
    return f"{100*x/total:.0f} %"


def report(rows, unknown, days, count=12):
    total = sum(r["cost"] for r in rows)
    period = "ostatni dzień" if days == 1 else f"ostatnie {days} dni"
    yield f"Zużycie Claude, {period}. Miara: cennik API z {PRICED}, do porównań; to nie rachunek ani procent limitu."
    if not total:
        yield "Nic w tym czasie."
    else:
        parts = [sum(r["parts"][i] for r in rows) for i in range(3)]
        yield f"Razem {total:.0f} $: "+", ".join(f"{name} {share(x, total)}" for name, x in zip(PARTS, parts))
        by_day = defaultdict(float)
        for r in rows:
            for day, x in r["days"].items():
                by_day[day] += x
        yield "Dni: "+" · ".join(f"{day[8:]}.{day[5:7]} {x:.0f} $" for day, x in sorted(by_day.items()))
        yield ""
        yield f"{'sesja':<34}{'zużycie':>9}{'udział':>8}{'kroki':>7}{'rozmowa':>10}  model"
        sessions = merged(rows)
        for r in sessions[:count]:
            model = max(r["models"], key=r["models"].get).removeprefix("claude-")
            size = f"{r['context']/r['steps']/1000:.0f} tys." if r["steps"] else "-"
            yield f"{plain(r['name'])[:33]:<34}{r['cost']:>7.1f} ${share(r['cost'], total):>8}{r['steps']:>7}{size:>10}  {plain(model)}"
        if len(sessions) > count:
            yield f"… i {len(sessions)-count} mniejszych, razem {sum(r['cost'] for r in sessions[count:]):.1f} $"
        back, helpers = sum(r["returns"] for r in rows), sum(r["helpers"] for r in rows)
        yield ""
        yield f"Powroty po ponad godzinie przerwy (rozmowa czytana od nowa): {share(back, total)}. Pomocnicy (subagenci): {share(helpers, total)}."
        yield "„Rozmowa” to średnia liczba tokenów czytana przy każdym kroku. Nowe, niezwiązane zadanie zaczynaj od /clear."
    if unknown:
        yield "Bez ceny, pominięte: "+", ".join(f"{plain(k)} ({v})" for k, v in sorted(unknown.items()))


def base(c):
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or c.home/".claude")/"projects"


def run(c, days, as_json, say=print):
    since = (datetime.now()-timedelta(days=days)).timestamp()
    rows, unknown = collect(base(c), since)
    if as_json:
        say(json.dumps({"days": days, "unit": "USD, API price list "+PRICED, "sessions": rows, "unknown_models": unknown}, ensure_ascii=False, indent=1))
    else:
        for line in report(rows, unknown, days):
            say(line)
