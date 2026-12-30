#!/usr/bin/env python3
"""Hubi upgrades itself with one command: `hubi update`, or `git pull && make upgrade` in a checkout.

The installer needs every session stopped. This stops them, installs, and starts
each again in its own conversation:

1. build this checkout, refuse uncommitted changes, compare with what is installed;
2. refuse while a session works (its name and why are printed), unless --now;
3. hand over to a transient user unit: it must outlive the session or the SSH
   connection the command was typed in. Everything after that is in its log;
4. there: pause the Codex timers, stop the sessions through the installed Hubi
   (which notes their conversations), install, start them again.

Until a session runs again it stays on the list for a host restart, so a power cut
in the middle brings it back too (with `hubi restore on`). The version replaced
is kept: a failed install puts it back, and --back returns to it by hand.
Only the standard library and commands of the installed Hubi are used here.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

UNIT = "hubi6-upgrade"
TIMERS = ("hubi6-codex-resume", "hubi6-codex-update")
SNAPSHOT = "/.claude/shell-snapshots/"                 # how Claude runs a command, also in the background


def run(*argv, timeout=120, **kw):
    return subprocess.run([str(a) for a in argv], capture_output=True, text=True, timeout=timeout, **kw)


def say(text):
    print(time.strftime("%H:%M:%S ")+text, flush=True)


def revision(bundle):
    try:
        return (Path(bundle)/"REVISION").read_text().strip()
    except OSError:
        return ""


def label(record):
    name = "" if record["instance"] == "primary" else " "+record["instance"]
    return f"{record['kind']} {Path(record['repo']).name}{name}"


def working(app, workloads, processes, own=""):
    """[(session, why)] that would lose something when stopped now. own: the scope this command runs in."""
    from hubi6.codex_reply import requests
    from hubi6.codex_restart import background, mcp_commands
    from hubi6.codex_resume import last_turn_event
    from hubi6.core.model import key_id
    statuses = app.claude_statuses(workloads)
    asked = {key_id("codex", r["codex"]["repo"], r["codex"]["instance"]) for r in requests(app.c)}
    out = []
    for w in workloads:
        if own and w.record.scope == own:
            continue
        inside, why = processes(w), None
        commands = [argv for pid, (_, argv) in (inside or {}).items() if pid != w.session.pid]
        if inside is None:
            why = "nie widać jej procesów"
        elif w.record.kind == "claude":
            status = statuses.get(w.record.id)
            if status != "idle":
                why = {"waiting": "czeka na Twój wybór", None: "nie podaje, co robi"}.get(status, "pracuje")
            elif any(SNAPSHOT in a for argv in commands for a in argv):
                why = "ma polecenie uruchomione w tle"
        elif w.record.kind == "codex":
            file = app.codex_file(w)
            last = last_turn_event(file) if file else None
            if w.record.key in asked:
                why = "ma zlecenie od innej sesji"
            elif file and (not last or last.get("type") == "task_started"):
                why = "pracuje"                       # no event: the turn is longer than the part read
            elif background(inside, mcp_commands(app.c.home), w.session.pid):
                why = "ma coś uruchomionego w tle"
            elif not file and app.store.conversation(w.record.key):
                why = "nie wiadomo, co robi"
        elif commands:
            why = "ma uruchomiony program ("+os.path.basename((commands[0] or ["?"])[0])+")"
        if why:
            out.append((label({"kind": w.record.kind, "repo": w.record.repo.path, "instance": w.record.instance}), why))
    return out


def refusal(c, ended):
    """What would make a stop or the installer refuse, known before anything stops: "" or the reason."""
    from hubi6.codex_update import read_state
    from hubi6.core.model import State
    if read_state(c).get("installing"):
        return "aktualizacja Codexa została przerwana w połowie; dokończ ją: hubi codex-update now"
    odd = [label({"kind": w.record.kind, "repo": w.record.repo.path, "instance": w.record.instance}) for w in ended if w.state != State.EXITED]
    return "stan tych sesji jest niejasny, sprawdź je w menu (i): "+", ".join(odd) if odd else ""


def present(app):
    """(sessions that run, sessions that ended or are damaged). The installer accepts neither."""
    from hubi6.core.model import HubiError, State
    s = app.runtime_snapshot()
    if not s.tmux_known or not s.systemd_known:
        raise HubiError("Runtime state UNKNOWN; inspect with: hubi doctor")
    running = [w for w in s.workloads if w.state in (State.RUNNING, State.ATTACHED) and w.session]
    return running, [w for w in s.workloads if w not in running and w.state != State.STOPPED]


def resumes(app, w):
    """Whether the session has a conversation to come back to. Without one Codex would show its list of old ones."""
    return w.record.kind == "claude" or w.record.kind == "codex" and bool(app.codex_conversation(w) or app.store.conversation(w.record.key))


def inherited():
    """systemd-run options that give the unit what `hubi start` typed here would pass on: keys, proxy, language, umask.
    Only names: systemd-run reads the values from its own environment, so they are not in anyone's `ps`."""
    from hubi6.services import ALLOW_ENV, LOCALE_ENV, launcher_umask
    places = ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "CLAUDE_CONFIG_DIR")
    return [f"--property=UMask={launcher_umask():04o}"]+[f"--setenv={name}" for name in ALLOW_ENV+LOCALE_ENV+places if name in os.environ and name != "PATH"]


def insist(back):
    """The same command again, but not waiting for the sessions that work: going back must stay going back."""
    words = ("--back " if back else "")+"--now"
    if os.environ.get("HUBI_UPDATE"):
        return "hubi update "+words
    return f'make upgrade ARGS="{words}"' if back else "make upgrade ARGS="+words


def own_scope():
    return Path("/proc/self/cgroup").read_text().strip().rpartition("/")[2]


def prepare(argv, root):
    """Everything that can refuse, before anything stops. Returns the exit code."""
    parser = argparse.ArgumentParser(prog="make upgrade", description="Aktualizacja Hubi: sesje wracają same do swoich rozmów.")
    parser.add_argument("--now", action="store_true", help="nie czekaj na sesje, które pracują (ich bieżąca praca się urwie)")
    parser.add_argument("--back", action="store_true", help="wróć do wersji sprzed ostatniej aktualizacji")
    parser.add_argument("--allow-dirty", action="store_true", help=argparse.SUPPRESS)      # the lab only
    args = parser.parse_args(argv)
    if os.getuid() == 0:
        parser.error("uruchom jako zwykły użytkownik, bez sudo")
    sys.path.insert(0, str(root))
    from hubi6 import autostart
    from hubi6.codex_restart import scope_processes
    from hubi6.config import Config, private_dir
    from hubi6.services import App
    c = Config.load()
    installed = c.home/".local/lib/hubi6"
    if not revision(installed):
        raise SystemExit("Hubi nie jest jeszcze zainstalowane: python3 dist/hubi6/install.py install --as-hubi")
    work = c.cache_base/"upgrade"
    private_dir(c.cache_base, create=True)
    private_dir(work, create=True)
    if run("systemctl", "--user", "is-active", UNIT+".service").stdout.strip() in ("active", "activating"):
        raise SystemExit(f"Aktualizacja już trwa; przebieg: {work/'log'}")
    if args.back:
        source = work/"previous"
        if not revision(source):
            raise SystemExit("Nie ma zapisanej poprzedniej wersji")
    else:
        sys.path.insert(0, str(root/"tools"))
        from build_v6 import build
        source = build(root)
        if json.loads((source/"SOURCE.json").read_text())["dirty"] and not args.allow_dirty:
            raise SystemExit("W katalogu są niezacommitowane zmiany; aktualizuję tylko z czystego kodu")
    if revision(source) == revision(installed):
        print(f"Masz już tę wersję ({revision(installed)[:12]})")
        return 0
    app = App(c)
    sessions, ended = present(app)
    if refusal(c, ended):
        raise SystemExit("Nic nie zatrzymano: "+refusal(c, ended))
    if not healthy(sys.executable, "-B", "-m", "hubi6", cwd=source):
        raise SystemExit("Nic nie zatrzymano: nowa wersja widzi błąd już teraz i zostałaby cofnięta. Zobacz: "
                         f"cd {source} && python3 -B -m hubi6 doctor")
    # The unit gives its sessions this PATH: a bare one would leave Codex without node.
    path = autostart.login_path(c)
    for name in sorted({c.agents[w.record.kind][0] for w in sessions if w.record.kind in c.agents}|{"tmux", "git"}):
        if not shutil.which(name, path=path):
            raise SystemExit(f"Powłoka logowania nie widzi programu {name}: sesje by nie wróciły. Dopisz jego katalog do PATH w ~/.profile")
    busy = working(app, sessions, scope_processes, own_scope())
    if busy and not args.now:
        print("Nic nie zatrzymano. Te sesje mają pracę w toku:")
        for name, why in busy:
            print(f"  {name}: {why}")
        print(f"Poczekaj, aż skończą, albo wpisz: {insist(args.back)} (ich bieżąca praca się urwie).")
        return 3
    # Copies: the checkout may change meanwhile, and "previous" is replaced on success only.
    shutil.rmtree(work/"next", ignore_errors=True)
    shutil.copytree(source, work/"next", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(Path(__file__).resolve(), work/"upgrade.py")
    (work/"log").write_text("")
    # A detached Python in the unit, not this process: stopping the sessions may end this one.
    extra = ["--allow-dirty"] if args.allow_dirty else []
    started = run("systemd-run", "--user", "--collect", "--quiet", "--unit="+UNIT, f"--setenv=PATH={path}", f"--setenv=HOME={c.home}", *inherited(),
                  f"--property=StandardOutput=append:{work/'log'}", f"--property=StandardError=append:{work/'log'}",
                  "/usr/bin/env", "python3", "-B", work/"upgrade.py", "--run", work, own_scope(), *(["--now"] if args.now else []), *extra)
    if started.returncode:
        raise SystemExit("Nie udało się uruchomić aktualizacji: "+started.stderr.strip())
    print(f"Aktualizuję {revision(installed)[:12]} → {revision(source)[:12]}, sesji do przywrócenia: {len(sessions)}.")
    if ended:
        print("Zakończone wcześniej, znikną z listy razem z ostatnim ekranem: "+", ".join(
            label({"kind": w.record.kind, "repo": w.record.repo.path, "instance": w.record.instance}) for w in ended))
    print("Przepadną tylko tekst wpisany i niewysłany oraz budziki i czekania ustawione w rozmowach (np. „sprawdź za godzinę”); przypomnij o nich sesjom.")
    print(f"Sesje zatrzymają się na chwilę i wrócą same. Przebieg: {work/'log'}", flush=True)
    return follow(work/"log")


def follow(log):
    """Show the unit's log until it ends; harmless when this process is stopped with its session."""
    seen = 0
    while True:
        state = run("systemctl", "--user", "is-active", UNIT+".service").stdout.strip()
        text = log.read_text()
        print(text[seen:], end="", flush=True)
        seen = len(text)
        if state not in ("active", "activating", "deactivating"):
            return 0 if text.rstrip().endswith(DONE) else 1
        time.sleep(1)


DONE = "Gotowe."


def pause_timers():
    """Stop the Codex timers that run; a pass under way ends by itself (npm may take 15 min)."""
    paused = [t for t in TIMERS if run("systemctl", "--user", "is-active", t+".timer").stdout.strip() == "active"]
    try:
        for t in paused:
            run("systemctl", "--user", "stop", t+".timer")
        end = time.monotonic()+1100
        while any(run("systemctl", "--user", "is-active", t+".service").stdout.strip() in ("active", "activating")
                  for t in TIMERS):                   # also one started by hand
            if time.monotonic() >= end:
                raise RuntimeError("Codex wciąż się aktualizuje; spróbuj później")
            time.sleep(1)
    except Exception:
        resume_timers(paused)
        raise
    return paused


def resume_timers(paused):
    for t in paused:
        if run("systemctl", "--user", "start", t+".timer").returncode:
            say(f"BŁĄD: timer {t} nie wrócił; włącz go: systemctl --user start {t}.timer")


def install(bundle, extra=()):
    """"" when installed, else why not. Never raises: the way back depends on the answer."""
    try:
        done = run(sys.executable, "-B", Path(bundle)/"install.py", "install", *extra, cwd="/", timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        return f"instalator: {type(e).__name__}"
    return "" if done.returncode == 0 else (done.stderr.strip() or f"kod {done.returncode}")


def healthy(*hubi, **kw):
    """Whether the installed Hubi answers and its runtime is whole (a missing agent is not its fault)."""
    try:
        return json.loads(run(*hubi, "doctor", "--json", **kw).stdout).get("runtime_ready") is True
    except Exception:  # noqa: BLE001 - no answer it can read is not a healthy one
        return False


def start(hubi, sessions):
    """Start each one that does not run; returns those that do not run a moment later,
    or None when that cannot be told. Never raises."""
    def running():
        try:
            listed = json.loads(run(hubi, "list", "--json").stdout)["workloads"]
            return {(w["type"], w["repo"], w["instance"]) for w in listed if w["state"] in ("RUNNING", "ATTACHED")}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
            say(f"BŁĄD: nie da się odczytać listy sesji: {type(e).__name__}")
            return None
    def missing():
        up = running()
        return None if up is None else [s for s in sessions if (s["kind"], s["repo"], s["instance"]) not in up]
    down = missing()
    for s in sessions if down is None else down:
        try:
            done = run(hubi, "start", s["kind"], s["repo"], "--instance", s["instance"], *(["--resume"] if s["resume"] else []), timeout=300)
            say(f"uruchomiona: {label(s)}" if done.returncode == 0 else f"BŁĄD: {label(s)}: {done.stderr.strip()}")
        except (OSError, subprocess.SubprocessError) as e:
            say(f"BŁĄD: {label(s)}: {type(e).__name__}")
    time.sleep(5)                                     # an agent that cannot run ends right after its start
    return missing()


def stop(hubi, app, workloads, keep):
    """Stop each one; those in keep stay on the list for a host restart. Returns what went wrong. Never raises."""
    from hubi6 import autostart
    stuck = []
    for w in workloads:
        name = label({"kind": w.record.kind, "repo": w.record.repo.path, "instance": w.record.instance})
        try:
            done = run(hubi, "stop", w.record.id)
            if done.returncode:
                stuck.append(f"{name}: {done.stderr.strip()}")
            if w.record.key in keep:
                autostart.want(app, w.record)         # a host restart in between brings it back
        except Exception as e:  # noqa: BLE001 - the others must still come back
            stuck.append(f"{name}: {type(e).__name__}")
    return stuck


def swap(work, hubi, installed, kept, app, workloads, keep, extra):
    """Stop the sessions and install; "" or why the new version is not in place."""
    stuck = stop(hubi, app, workloads, keep)
    if stuck:
        return "nie zatrzymały się: "+"; ".join(stuck)
    say(f"zatrzymano sesji: {len(workloads)}; instaluję {revision(work/'next')[:12]}")
    failure = install(work/"next", extra)
    if not failure and not healthy(hubi):
        failure = "po instalacji hubi doctor zgłasza błąd"
    if failure and (revision(installed) != revision(kept) or not healthy(hubi)):
        again = install(kept, ["--allow-dirty"])
        say("wróciła poprzednia wersja" if not again else f"BŁĄD: poprzednia wersja też się nie zainstalowała: {again}")
    return failure


def replace(work, own, now=False, extra=()):
    """In the unit: stop, install, start. Returns the exit code.

    own: the scope the command was typed in; its session works on this very command.
    From the first stop on, whatever happens, every session that ran is started again."""
    sys.path.insert(0, str(work/"next"))
    from hubi6 import autostart
    from hubi6.codex_restart import scope_processes
    from hubi6.config import Config
    from hubi6.services import App
    c = Config.load()
    app = App(c)
    hubi, installed, kept = c.home/".local/bin/hubi6", c.home/".local/lib/hubi6", work/"kept"
    paused = pause_timers()
    try:
        found, ended = present(app)
        why = refusal(c, ended)
        busy = [] if now else working(app, found, scope_processes, own)
        if why or busy:
            say("Nic nie zatrzymano: "+(why or "w międzyczasie zaczęła się praca: "+"; ".join(f"{n} {w}" for n, w in busy)))
            return 3
        sessions = [{"kind": w.record.kind, "repo": w.record.repo.path, "instance": w.record.instance,
                     "resume": resumes(app, w)} for w in found]
        autostart.prune(app, app.runtime_snapshot())   # a session the owner closed must not come back after a host restart
        keep = {w.record.key for w in found}|set(autostart.load(c))
        shutil.rmtree(kept, ignore_errors=True)
        shutil.copytree(installed, kept, ignore=shutil.ignore_patterns("__pycache__"))
        try:
            failure = swap(work, hubi, installed, kept, app, found+ended, keep, extra)
        except Exception as e:  # noqa: BLE001 - the sessions are stopped: they come back whatever it was
            failure = f"{type(e).__name__}: {e}"
        down = start(hubi, sessions)
        try:
            autostart.report_asking(app, [w.record.id for w in present(app)[0]], say=say)
        except Exception as e:  # noqa: BLE001 - only a hint for the owner
            say(f"nie wiadomo, czy któraś sesja czeka na wybór: {type(e).__name__}")
        if failure:
            say("BŁĄD: nie zaktualizowano: "+failure)
        else:
            shutil.rmtree(work/"previous", ignore_errors=True)
            kept.rename(work/"previous")
        if down is None:
            say("BŁĄD: nie da się sprawdzić, które sesje działają; zajrzyj do menu Hubi")
        elif down:
            say("BŁĄD: nie działają: "+", ".join(label(s) for s in down)+". Uruchom je w menu Hubi (r); powrót do poprzedniej wersji: hubi update --back")
        if failure or down or down is None:
            return 1
        say(f"Hubi {revision(installed)[:12]}, sesji z powrotem: {len(sessions)}. {DONE}")
        return 0
    finally:
        resume_timers(paused)


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--run"]:
            raise SystemExit(replace(Path(sys.argv[2]), sys.argv[3], "--now" in sys.argv[4:], ["--allow-dirty"] if "--allow-dirty" in sys.argv[4:] else []))
        raise SystemExit(prepare(sys.argv[1:], Path(__file__).resolve().parent.parent))
    except Exception as e:  # noqa: BLE001 - one line for the person, whatever it was
        print(f"Aktualizacja Hubi: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        raise SystemExit(2)
