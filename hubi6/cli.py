import argparse
import contextlib
import errno
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import subprocess
import sys
import traceback

from . import LABEL, __version__, autostart, light, restore_wait
from .config import Config
from .core.model import HubiError, State, Unavailable, display
from .i18n import DEFAULT_INSTANCE, DEFAULT_NAME, HEALTH_PL, RUNTIME_PL, STATE_PL, instance_of, name_pl, pl, plural


class PolishHelp(argparse.HelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        # argparse passes prefix="" when it only wants the program name of a subcommand.
        return super().add_usage(usage, actions, groups, "użycie: " if prefix is None else prefix)


def polish(**kw):
    """A parser whose usage line, section titles and -h text are Polish."""
    p = argparse.ArgumentParser(formatter_class=PolishHelp, add_help=False, **kw)
    p._positionals.title, p._optionals.title = "argumenty", "opcje"
    p.add_argument("-h", "--help", action="help", help="pokaż tę pomoc")
    return p


def parser():
    p = polish(prog="hubi", description=f"Hubi {LABEL}: agenci i terminale w systemd/tmux. Bez polecenia otwiera menu.")
    p._positionals.title = "polecenia"
    p.add_argument("--version", action="version", version="Hubi "+__version__, help="pokaż wersję")
    p.add_argument("--config", help="inny plik konfiguracji TOML")
    p.add_argument("--debug", action="store_true", help="pełne ślady błędów")
    p.add_argument("--classic", action="store_true", help="klasyczne menu liniowe (awaryjne)")
    sub = p.add_subparsers(dest="command", parser_class=polish)
    as_json = "wynik w formacie JSON"
    for name, text in (("doctor", "diagnostyka środowiska"), ("list", "lista sesji")):
        c = sub.add_parser(name, help=text)
        c.add_argument("--json", action="store_true", help=as_json)
    c = sub.add_parser("start", help="uruchom sesję w tle i wypisz jej ID")
    c.add_argument("type", choices=("codex", "claude", "terminal"), help="rodzaj sesji")
    c.add_argument("repo", help="nazwa albo ścieżka repozytorium; ~ = katalog domowy (bez repo)")
    c.add_argument("--instance", default="primary", metavar="NAZWA", help=f"nazwa sesji (domyślnie: {DEFAULT_NAME})")
    c.add_argument("--resume", action="store_true", help="wznów rozmowę")
    c.add_argument("--json", action="store_true", help=as_json)
    for name in ("codex", "claude", "terminal"):
        if name == "terminal":
            c = sub.add_parser(name, help="uruchom terminal w repozytorium albo w katalogu domowym (jeśli trzeba) i wejdź")
            c.add_argument("repo", nargs="?", help="nazwa albo ścieżka repozytorium; bez niej albo ~ = katalog domowy (bez repo)")
        else:
            # An agent never falls back to ~: with bypassPermissions it would act on
            # the whole home directory. A missing or empty $REPO must be an error.
            c = sub.add_parser(name, help=f"uruchom {name} w repozytorium (jeśli trzeba) i wejdź")
            c.add_argument("repo", help="nazwa albo ścieżka repozytorium; ~ = katalog domowy (bez repo), tylko jawnie")
        c.add_argument("instance", nargs="?", default="primary", metavar="NAZWA",
                       help=f"nazwa sesji (domyślnie: {DEFAULT_NAME})")
        if name != "terminal":
            c.add_argument("--resume", action="store_true", help="wznów rozmowę")
        c.add_argument("--mode", choices=("normal", "view", "shared", "takeover"), default="normal", help="tryb wejścia")
    names = (f"Sesja „{DEFAULT_NAME}” to nazwa domyślna i można ją pominąć (w JSON: name „{DEFAULT_NAME}”, "
             f"instance „{DEFAULT_INSTANCE}”). Inne sesje znajdziesz w `hubi list`.")
    c = sub.add_parser("pane", help="panel tmux działającej sesji (np. %%14), do wysyłania do niej z innych narzędzi",
                       epilog="Kody wyjścia: 0 = wypisano panel; 4 = tej sesji teraz nie ma albo nie działa (ponów później); "
                              "2 = każdy inny błąd, np. nieznane repozytorium. "+names)
    c.add_argument("type", choices=("codex", "claude", "terminal"), help="rodzaj sesji")
    c.add_argument("repo", help="nazwa albo ścieżka repozytorium; ~ = katalog domowy (bez repo)")
    c.add_argument("instance", nargs="?", default="primary", metavar="NAZWA",
                   help=f"nazwa sesji (domyślnie: {DEFAULT_NAME})")
    c.add_argument("--json", action="store_true", help=as_json+", z gniazdem tmux")
    c = sub.add_parser("send", help="wyślij tekst do działającej sesji po nazwie (wklejenie + Enter)",
                       epilog="Kody wyjścia: 0 = wysłano; 4 = tej sesji teraz nie ma, nie działa, ktoś przewija jej panel albo w jej polu jest "
                              "tekst lub okno wyboru, nic nie wysłano (ponów później); 2 = każdy inny błąd, np. nieznane repozytorium albo znaki "
                              "sterujące w treści. "+names)
    c.add_argument("type", choices=("codex", "claude", "terminal"), help="rodzaj sesji")
    c.add_argument("repo", help="nazwa albo ścieżka repozytorium; ~ = katalog domowy (bez repo)")
    c.add_argument("instance", nargs="?", default="primary", metavar="NAZWA",
                   help=f"nazwa sesji (domyślnie: {DEFAULT_NAME})")
    c.add_argument("-m", "--message", metavar="TEKST", help="treść; bez tej opcji czytana ze standardowego wejścia")
    c.add_argument("--no-reply", action="store_true",
                   help="do Codexa z sesji Hubi: nie czekaj na odpowiedź (bez tego wróci ona sama do sesji, która pyta)")
    c.add_argument("--no-enter", action="store_true", help="tylko wklej, bez naciskania Enter")
    c = sub.add_parser("notify", help="sygnał na telefon właściciela (ntfy), gdy sesja potrzebuje jego odpowiedzi",
                       epilog="Ustawienia: ~/.config/hubi6/ntfy.toml (url, topic), token opcjonalnie w ~/.config/hubi6/ntfy.token (0600). "
                              "Kody wyjścia: 0 = ntfy potwierdziło albo właściciel pisze teraz w tej sesji; 2 = nie wysłano.")
    c.add_argument("-m", "--message", metavar="TEKST", required=True, help="krótkie pytanie, bez haseł i danych prywatnych")
    c.add_argument("--force", action="store_true", help="wyślij także wtedy, gdy właściciel pisze teraz w tej sesji")
    for name, text in (("stop", "zatrzymaj sesję"), ("inspect", "szczegóły sesji (JSON)"), ("attach", "wejdź do sesji"),
                       ("reconcile", "napraw niespójną sesję")):
        c = sub.add_parser(name, help=text)
        c.add_argument("id", help="ID sesji z polecenia list")
        if name in ("stop", "reconcile"):
            c.add_argument("--generation", help="odrzuć nieaktualne potwierdzenie")
        if name == "attach":
            c.add_argument("--mode", choices=("normal", "view", "shared", "takeover"), default="normal", help="tryb wejścia")
    c = sub.add_parser("guard", help="strażnik limitu Codexa: podgląd i sterowanie",
                       epilog="Zmiana CP albo celu tylko w stanie RUNNING (w pauzie zgubiłaby stan pauzy); ponowny start "
                              "z tym samym CP i celem zawsze. Nazwy sesji jak w Hubi: codex/praca, claude/praca, "
                              "codex/praca/temp-rev; numerów paneli (%%N) nie przyjmuje.")
    g = c.add_subparsers(dest="guard_command", required=True, parser_class=polish)
    s = g.add_parser("status", help="stan strażnika")
    s.add_argument("--limits", action="store_true", help="odczytaj też limity Codexa (5–20 s, najwyżej co 2 min)")
    s.add_argument("--json", action="store_true", help=as_json)
    s = g.add_parser("log", help="ostatnie wpisy logu strażnika")
    s.add_argument("-n", type=int, default=20, metavar="LICZBA", help="ile wpisów (domyślnie 20)")
    s = g.add_parser("cp", help="uruchom strażnika ponownie z nowym CP")
    s.add_argument("cp", metavar="CP", help="np. CP21")
    s = g.add_parser("who", help="uruchom strażnika ponownie z innym Codexem i kontaktem")
    s.add_argument("codex", metavar="CODEX", help="np. codex/praca")
    s.add_argument("contact", metavar="KONTAKT", help="np. claude/praca albo codex/praca/temp-rev")
    g.add_parser("stop", help="zatrzymaj strażnika")
    s = g.add_parser("start", help="uruchom strażnika (bez argumentów: z ostatnim ustawieniem)")
    s.add_argument("words", nargs="*", metavar="CP CODEX KONTAKT", help="np. CP21 codex/praca claude/praca")
    s = g.add_parser("limits", help="progi strażnika; z liczbami: uruchom ponownie z nowymi progami (ten sam CP i cel)",
                     epilog="Progi to liczby całkowite 0–100, bez %%. Zwykle stop tygodniowy jest niższy niż pauza 5 h. "
                            "Działający strażnik startuje ponownie z tym samym CP i celem (stan pauzy wraca z pliku); "
                            "w blokadzie tygodniowej odmawia. Gdy strażnik nie działa, progi czekają na następny start.")
    s.add_argument("percents", nargs="*", metavar="PAUZA_5H STOP_TYDZIEŃ", help="np. 7 1: pauza 5 h przy <= 7%%, "
                   "stop tygodniowy przy <= 1%%")
    s.add_argument("--idle", metavar="MINUTY", help="koniec po tylu minutach bezczynności Codexa (WD_IDLE_MIN)")
    s.add_argument("--max-hours", metavar="GODZINY", help="najdłuższy czas pracy strażnika (WD_MAX_HOURS)")
    s = g.add_parser("version", help="wersje strażnika; z argumentem: przełącz na tę wersję i uruchom ponownie")
    s.add_argument("version", nargs="?", metavar="WERSJA", help="np. v4.8")
    c = sub.add_parser("codex-update", help="aktualizacja Codexa: gdy żaden Codex nie pracuje, sprawdzona, z powrotem",
                       description="status: stan ostatniej próby; now: zaktualizuj teraz; back: wróć do poprzedniej wersji "
                                   "(ta zostaje pominięta); auto: uruchamiane przez timer; "
                                   "timer on|off: aktualizacja o 4:00 czasu polskiego, a potem co 10 min, aż się uda. "
                                   "Wolne sesje Codexa Hubi zamyka i przywraca w ich rozmowach.")
    c.add_argument("action", nargs="?", default="status", choices=("status", "now", "back", "auto", "timer"))
    c.add_argument("switch", nargs="?", choices=("on", "off"))
    c = sub.add_parser("codex-resume", help="Codex rusza sam po odnowieniu limitu: stan, włącz/wyłącz",
                       description="Co minutę Hubi sprawdza, czy któryś działający Codex stanął na limicie (zapisuje to sam Codex). "
                                   "Gdy limit wróci, wysyła mu raz „kontynuuj”. Nie potrzebuje CP. Zastępuje strażnika.")
    c.add_argument("action", nargs="?", default="status", choices=("status", "on", "off", "tick"),
                   help="status (domyślnie); tick = jedno sprawdzenie, uruchamiane przez timer")
    c = sub.add_parser("restore", help="sesje wracają po restarcie hosta: lista, wznowienie teraz, włącz/wyłącz",
                       description="Hubi pamięta sesje, które mają działać (start dopisuje, hubi stop usuwa). "
                                   "Po restarcie hosta usługa hubi6-restore uruchamia każdą z nich w jej rozmowie, "
                                   "z PATH Twojej powłoki logowania.")
    c.add_argument("action", nargs="?", default="status", choices=["status", "now", "on", "off"],
                   help="status (domyślnie), now = wznów teraz brakujące, on/off = po restarcie hosta")
    c = sub.add_parser("search", help="szukaj w dawnych rozmowach Claude i Codexa",
                       description="Wypisuje, kto to napisał, kiedy, w której sesji i gdzie: ID:NUMER. Pokaż to miejsce: --show ID:NUMER. "
                                   "Szuka agentsview (MIT), tylko na tym hoście; działa tylko na czas szukania.")
    c.add_argument("words", nargs="*", metavar="SŁOWA", help="czego szukać; dokładny tekst jest na początku wyników")
    c.add_argument("--mine", action="store_true", help="tylko to, co wpisano do sesji Claude, bez znanych wiadomości innych sesji i automatów")
    c.add_argument("--all", action="store_true", help="także wyniki narzędzi, wiadomości systemowe i od innych sesji")
    c.add_argument("--repo", metavar="REPO", help="tylko rozmowy z tego repozytorium")
    c.add_argument("--since", metavar="OKRES", help="tylko sesje czynne od: 12h, 14d, 2w albo RRRR-MM-DD")
    c.add_argument("-n", type=int, metavar="LICZBA", help="ile wyników (domyślnie 10); z --show: ile wiadomości przed i po (domyślnie 2)")
    act = c.add_mutually_exclusive_group()
    act.add_argument("--show", metavar="ID:NUMER", help="pokaż rozmowę w tym miejscu")
    act.add_argument("--on", action="store_true", help="włącz: pobierz agentsview i zbuduj spis rozmów (ok. 1 GB)")
    act.add_argument("--off", action="store_true", help="wyłącz i usuń spis; rozmowy zostają")
    c = sub.add_parser("usage", help="która sesja Claude ile zużyła i na co",
                       description="Liczy z zapisów rozmów Claude Code na tym hoście, w cenniku API: do porównań, to nie rachunek ani procent limitu. "
                                   "Codexa nie liczy.")
    c.add_argument("--days", type=int, default=7, metavar="LICZBA", help="ile ostatnich dni (domyślnie 7)")
    c.add_argument("--json", action="store_true", help=as_json)
    c = sub.add_parser("new", help="nowe repozytorium: na GitHubie i w katalogu roboczym",
                       description="Tworzy repozytorium na Twoim koncie GitHub (z README) i pobiera je do katalogu roboczego. Wypisuje ścieżkę.")
    c.add_argument("name", metavar="NAZWA", help="litery bez ogonków, cyfry, - _ .")
    c.add_argument("--public", action="store_true", help="publiczne (bez tego: prywatne)")
    c = sub.add_parser("delete", help="skasuj repozytorium: z dysku do kosza Hubi, z GitHuba osobno",
                       description="Przenosi repozytorium z katalogu roboczego do kosza Hubi; cofa to --undo. Hubi nigdy nie opróżnia kosza. "
                                   "Na GitHubie nic nie zmienia bez --github, a i wtedy trzeba przepisać nazwę repo.")
    c.add_argument("name", metavar="NAZWA", nargs="?", help="nazwa katalogu; z --github także WŁAŚCICIEL/NAZWA, gdy repo nie ma na dysku")
    act = c.add_mutually_exclusive_group()
    act.add_argument("--github", action="store_true", help="skasuj też z GitHuba (tego możesz nie cofnąć)")
    act.add_argument("--undo", action="store_true", help="przywróć z kosza repo skasowane jako ostatnie pod tą nazwą")
    act.add_argument("--list", action="store_true", help="pokaż kosz")
    c = sub.add_parser("update", help="wgraj najnowsze Hubi z GitHuba; sesje wracają same",
                       description="Pobiera najnowszą wersję z GitHuba, zatrzymuje sesje na chwilę, wgrywa ją i uruchamia każdą sesję w jej rozmowie. "
                                   "Gdy któraś sesja pracuje, nic nie zatrzymuje. Nieudane wgranie samo przywraca poprzednią wersję.",
                       epilog="Kody wyjścia: 0 = wgrano albo masz już najnowszą; 3 = któraś sesja pracuje, nic nie zmieniono; inny = błąd.")
    c.add_argument("--now", action="store_true", help="nie czekaj na sesje, które pracują (ich bieżąca praca się urwie)")
    c.add_argument("--back", action="store_true", help="wróć do wersji sprzed ostatniej aktualizacji (można razem z --now)")
    c = sub.add_parser("github", help="repozytoria na GitHubie")
    g = c.add_subparsers(dest="github_command", required=True, parser_class=polish)
    ls = g.add_parser("list", help="lista repozytoriów")
    ls.add_argument("--json", action="store_true", help=as_json)
    ls.add_argument("--refresh", action="store_true", help="pobierz listę na nowo")
    ls.add_argument("--offline", action="store_true", help="tylko pamięć podręczna, bez sieci")
    clone = g.add_parser("clone", help="sklonuj repozytorium do katalogu roboczego")
    clone.add_argument("repo", help="nazwa repozytorium na GitHubie")
    return p


def typed(question):
    try:
        return input(question).strip()
    except EOFError:
        return ""


def delete(app, args):
    from .github import GitHub
    from .trash import Trash
    trash = Trash(app)
    if args.list:
        for name, when, path in trash.list():
            print(f"{when}  {name}  {path}")
        return 0
    if not args.name:
        raise HubiError("Give a repository name, --list or --undo")
    if args.undo:
        print(f"Przywrócono: {trash.undo(args.name)}")
        return 0
    if not sys.stdin.isatty():                       # an agent or a script never deletes a repository by itself
        raise HubiError("Deleting needs a person at a terminal")
    remote = re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+", args.name, re.ASCII) if args.github else None
    if remote:
        name = args.name
    else:
        ref = app.git.resolve(args.name)
        only = trash.check(ref)
        if only:
            print("Tylko na tym komputerze: "+", ".join(only))
        if typed(f"Przenieść {ref.path} do kosza Hubi? Wpisz tak: ").lower() != "tak":
            print("Anulowano")
            return 1
        trash.put(ref)
        short = os.path.basename(ref.path)
        print(f"W koszu. Cofnięcie: hubi delete --undo {short}")
        name = ref.origin.removeprefix("github.com/")
        if not args.github:
            if name:
                print(f"Na GitHubie zostaje {name}; skasujesz je przez: hubi delete {name} --github")
            return 0
        if not name:
            print("To repo nie ma adresu na GitHubie, więc tam nie ma czego kasować")
            return 0
    gh = GitHub(app)
    name = gh.deletable(name)
    print("Z GitHuba znikną też issues, PR i commity, których tu nie pobrano, a przy prywatnym repo także jego forki.")
    gh.delete(name, typed(f"Skasować {name} z GitHuba? Tego możesz nie cofnąć. Przepisz {name}: "))
    print(f"Skasowano na GitHubie: {name}")
    return 0


def restore_line(app):
    wanted = len(autostart.load(app.c))
    if not autostart.enabled(app.c):
        return f"Po restarcie hosta: nic nie wróci samo (włącz: hubi restore on); na liście {wanted} {plural(wanted, 'sesja', 'sesje', 'sesji')}"
    return f"Po restarcie hosta: wrócą same ({wanted} {plural(wanted, 'sesja', 'sesje', 'sesji')})"


def restore(app, args):
    if args.action in ("on", "off"):
        autostart.switch(app, args.action == "on")
        print(restore_line(app))
        return 0
    if args.action == "now":
        started, failed = autostart.restore(app)
        print(f"wznowiono: {len(started)}, błędy: {len(failed)}")
        return 1 if failed else 0
    print(restore_line(app))
    for e in autostart.load(app.c).values():
        print(f"  {e['kind']}/{name_pl(e['instance'])}  {display(e['repo'])}")
    try:
        settings = restore_wait.load(app.c)
    except HubiError as e:
        print(f"Czekanie na usługi wyłączone: {display(str(e))}", file=sys.stderr)
        return 1
    if settings.urls:
        print(f"Sesje Claude poczekają na {restore_wait.names(settings.urls)}, najwyżej {settings.limit:g} s")
    line = restore_wait.summary(app.c)
    if line:
        print("Claude: "+line[1])
    return 0


def menu(app, classic):
    """The Polish dashboard, with the line-oriented menu as a safety net.

    Hubi is the SSH login entry point: an unexpected fault in the richer menu
    must degrade to the reviewed fallback instead of leaving no menu at all.
    """
    from .tui import run as classic_menu
    if classic or os.environ.get("HUBI6_UI") == "classic":
        return classic_menu(app)
    from .menu import run as dashboard
    try:
        return dashboard(app)
    except (HubiError, OSError):
        raise                                          # expected errors and a vanished terminal are not faults
    except Exception as e:
        logging.getLogger("hubi6").error("Dashboard failed type=%s; using classic menu", type(e).__name__)
        print(f"Hubi: nowe menu zgłosiło błąd ({type(e).__name__}); uruchamiam menu klasyczne.", file=sys.stderr)
        return classic_menu(app)


def execute(args):
    from .services import App
    app = App(Config.load(args.config))
    if args.debug:
        handler = logging.StreamHandler()
        logger = logging.getLogger("hubi6")
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
    # Read-only commands never create state, config, logs, locks or runtime dirs.
    # search writes only its own index in the cache.
    # send writes nothing but its per-session lock and, to Codex from a session, the open request (codex_reply); no log.
    if args.command not in ("list", "doctor", "inspect", "pane", "send", "search", "usage"):
        app.c.prepare()
        handler = RotatingFileHandler(app.c.state_base/"hubi6.log", maxBytes=1048576, backupCount=3)
        logging.getLogger("hubi6").addHandler(handler)
    if args.command is None:
        return menu(app, args.classic)
    if args.command == "doctor":
        from .doctor import doctor
        result = doctor(app)
        print(json.dumps(result, ensure_ascii=True, indent=2) if args.json else
              "Diagnostyka: "+result["status"]+"\n"+
              "\n".join(f"{k}: {display(v)}" for k, v in result["checks"].items()))
        return {"PASS": 0, "WARN": 3, "FAIL": 1}[result["status"]]
    if args.command == "list":
        from .guard import Guard, summary
        s = app.snapshot()
        with contextlib.suppress(OSError, HubiError):
            autostart.prune(app, s)
        try:
            watch = Guard(app).status(log_lines=0)
        except HubiError:
            watch = None
        if args.json:
            data = s.data()
            if watch is not None:
                data["guard"] = watch.data()
            print(json.dumps(data, ensure_ascii=True, indent=2))
        else:
            print("Runtime: "+RUNTIME_PL.get(s.runtime_health, s.runtime_health))
            asking = app.asking(s.workloads)
            for w in s.workloads:
                state = STATE_PL[w.state]+(" · czeka na Twój wybór" if w.record.id in asking else "")
                print(f"{w.record.id}  {w.record.kind}/{name_pl(w.record.instance)}  {state}  repo:{HEALTH_PL[w.repo_health]}  "
                      f"klienci:{w.session.attached if w.session else 0}  {display(w.record.repo.path)}")
            from .codex_resume import summary as resume_summary
            resume = resume_summary(app.c)
            if resume:
                print("Strażnik: "+resume[1])
            if watch is not None and watch.configured and (watch.running or not resume):
                print("Strażnik: "+summary(watch))
            from .codex_update import read_state, summary as update_summary
            line = update_summary(read_state(app.c))
            if line:
                print("Codex: "+line[1])
            line = restore_wait.summary(app.c)
            if line:
                print("Claude: "+line[1])
            line = light.summary(app.c.config_base)
            if line:
                print(line)
            print(restore_line(app))
            for issue in s.issues:
                print(pl(display(issue)), file=sys.stderr)
        return 0 if s.runtime_health == "OK" and all(w.state != State.UNKNOWN for w in s.workloads) else 1
    if args.command == "codex-update":
        return codex_update(app, args)
    if args.command == "codex-resume":
        return codex_resume(app, args)
    if args.command == "start":
        r = app.start(args.type, args.repo, instance_of(args.instance), args.resume)
        print(json.dumps(r.data(), ensure_ascii=True) if args.json else r.id)
    elif args.command in ("codex", "claude", "terminal"):
        return app.open(args.command, args.repo, instance_of(args.instance), getattr(args, "resume", False), args.mode)
    elif args.command in ("stop", "reconcile"):
        app.stop(args.id, args.generation, repair=args.command == "reconcile")
    elif args.command == "inspect":
        print(json.dumps(app.find(args.id).data(), ensure_ascii=True, indent=2))
    elif args.command == "pane":
        w = app.pane(args.type, args.repo, instance_of(args.instance))
        print(json.dumps({"pane": w.session.pane, "socket": str(app.c.socket), "id": w.record.id,
                          "tmux_session": w.record.session, "state": w.state.value}, ensure_ascii=True)
              if args.json else w.session.pane)
    elif args.command == "send":
        if args.message is None:
            if sys.stdin is None or sys.stdin.isatty():
                raise HubiError("Message missing: use -m TEXT or standard input")
            text = sys.stdin.read()
        else:
            text = args.message
        request = ready = None
        waits = contextlib.nullcontext()
        if args.type == "codex":
            from .codex_update import WAIT_NOTICE, start_lock
            waits = start_lock(app.c, on_wait=lambda: app.notice(WAIT_NOTICE))   # an update may have closed it for a moment
        with waits:
            if args.type == "codex" and not args.no_enter:
                from . import codex_reply                   # never a local codex_resume here: that is the command below
                from .codex_resume import input_empty
                ready = input_empty                         # never submit the owner's draft, never choose in a dialog
                if not args.no_reply:
                    text, request = codex_reply.ask(app, args.repo, instance_of(args.instance), text, os.environ)
            if request:
                codex_reply.note(app, request)              # before the message: a fast answer must find it
            try:
                app.send(args.type, args.repo, instance_of(args.instance), text, enter=not args.no_enter, ready=ready)
            except HubiError as e:
                from .services import Pasted
                if request and not isinstance(e, Pasted):   # it did not arrive; anything else (a kill) leaves the request open
                    codex_reply.forget(app.c, request)
                raise
        if request:
            print("Wysłano. Gdy Codex skończy, jego odpowiedź przyjdzie do tej sesji sama. Nie szukaj jej na jego ekranie ani w plikach.")
    elif args.command == "attach":
        return app.attach(args.id, args.mode)
    elif args.command == "guard":
        return guard(app, args)
    elif args.command == "restore":
        return restore(app, args)
    elif args.command == "notify":
        return notify(app, args)
    elif args.command == "search":
        return search(app, args)
    elif args.command == "usage":
        from . import usage
        if not 1 <= args.days <= 3650:
            raise HubiError(f"Days must be a whole number 1-3650: {args.days}")
        usage.run(app.c, args.days, args.json)
    elif args.command == "update":
        from . import update
        return update.run(app.c, args.now, args.back)
    elif args.command == "new":
        from .github import GitHub
        print(GitHub(app).create(args.name, private=not args.public).path)
    elif args.command == "delete":
        return delete(app, args)
    elif args.command == "github":
        from .github import GitHub
        gh = GitHub(app)
        if args.github_command == "clone":
            print(gh.clone(args.repo).path)
        else:
            result = gh.list(args.refresh, args.offline)
            view = gh.view(result)
            if args.json:
                print(json.dumps({"repos": view, "cached": result.cached, "stale": result.stale, "error": result.error}, ensure_ascii=True, indent=2))
            else:
                for repo in view:
                    print(f"{'lokalne' if repo['local'] else 'zdalne':8} {repo['nameWithOwner']}"
                          f"{' prywatne' if repo['isPrivate'] else ''}{' fork' if repo['isFork'] else ''}{' archiwum' if repo['isArchived'] else ''}")
                if result.error:
                    print(pl(result.error), file=sys.stderr)
    return 0


def codex_resume(app, args):
    from . import codex_resume as cr
    from . import codex_reply
    if args.action == "tick":
        failed = None
        for step in (cr.tick, codex_reply.tick):        # trouble in one never stops the other
            try:
                for line in step(app):
                    logging.getLogger("hubi6").info("codex-resume: %s", line)
                    print(line)
            except (HubiError, OSError, subprocess.SubprocessError) as e:
                failed = e
        if failed:
            raise failed
        return 0
    if args.action in ("on", "off"):
        cr.switch(app, args.action == "on")
    line = cr.summary(app.c)
    print("Wznawianie Codexa po limicie: "+(line[1] if line else "wyłączone"))
    waiting = len(codex_reply.requests(app.c))
    print("Odpowiedzi Codexa do sesji, które pytały: "+(f"wracają same, w toku: {waiting}" if line else
          "nie wracają same"+(f", czeka: {waiting}" if waiting else "")))
    return 0


def codex_update(app, args):
    from . import codex_update as cu
    if args.action == "timer":
        if args.switch is None:
            raise HubiError("Say timer on or timer off")
        cu.timer(app.c, args.switch == "on")
        print("Aktualizacja Codexa włączona (o 04:00 czasu polskiego, potem co 10 min, aż się uda)." if args.switch == "on"
              else "Aktualizacja Codexa wyłączona.")
        return 0
    from .codex_restart import Sessions
    # By hand the owner is there and wants it now; the timer keeps out of anyone's way.
    updater = cu.Updater(app.c, sessions=Sessions(app, quiet=60, attached=600) if args.action == "now" else Sessions(app))
    if args.action == "status":
        state = cu.read_state(app.c)
        print(f"Codex: {updater.installed() or 'brak'}")
        line = cu.summary(state)
        if line:
            print(line[1])
        if state.get("checked"):
            print(f"Ostatnie sprawdzenie: {cu.when(state['checked'])} — {state.get('detail', '')}")
        if state.get("skipped"):
            print("Pominięte wersje: "+", ".join(state["skipped"]))
        return 0
    state = updater.back() if args.action == "back" else updater.auto() if args.action == "auto" else updater.update()
    if state is None:
        return 0
    line = cu.summary(state)
    print(line[1] if line else state.get("detail", ""))
    if state.get("restarting"):
        return 1
    return {"updated": 0, "current": 0, "skipped": 0, "rolled_back": 0, "waiting": 3}.get(state.get("result"), 1)


def guard(app, args):
    from .guard import Guard, Setup, canonical, log_line, report, thresholds_note, thresholds_text
    g = Guard(app)
    command = args.guard_command
    if command == "status":
        s = g.status(remember=True)
        if args.limits and s.configured:
            s.limits, s.limits_at = g.limits(s.setup)
        print(json.dumps(s.data(), ensure_ascii=True, indent=2) if args.json else "\n".join(report(s)))
        return 0
    g.require()
    if command == "log":
        s = g.status(log_lines=max(1, min(args.n, 500)))
        for line in s.log:
            print(log_line(line, s.setup.codex if s.setup else ""))
    elif command == "stop":
        print("Zatrzymano strażnika." if g.stop() else "Strażnik nie działał.")
    elif command == "start":
        setup = None
        if args.words:
            if len(args.words) != 3:
                raise HubiError("Give CP, Codex and contact, or nothing")
            cp, codex, contact = args.words
            setup = Setup(cp, canonical(codex, kind="codex"), canonical(contact))
        setup = g.start(setup)
        print(f"Strażnik działa: {setup.words()}")
    elif command == "cp":
        old, new = g.change_cp(args.cp)
        print(f"Strażnik działa: {new.words()} (było {old.cp})")
    elif command == "who":
        old, new = g.change_who(args.codex, args.contact)
        print(f"Strażnik działa: {new.words()} (było {old.codex} → {old.contact})")
    elif command == "limits":
        values = {}
        if args.percents:
            if len(args.percents) != 2:
                raise HubiError("Give the 5-hour pause and the weekly stop, e.g. 7 1")
            values["WD_LOW"], values["WD_WEEK_LOW"] = args.percents
        if args.idle is not None:
            values["WD_IDLE_MIN"] = args.idle
        if args.max_hours is not None:
            values["WD_MAX_HOURS"] = args.max_hours
        if not values:
            s = g.status(log_lines=0)
            if not s.setup:
                raise HubiError("No earlier guard setup known; give CP, Codex and contact")
            print(("Progi: " if s.source == "unit" else "Progi (ostatnie ustawienie): ")+thresholds_text(s.setup))
            note = thresholds_note(s.setup)
            if note:
                print(note[0].upper()+note[1:])
            return 0
        old, new, restarted = g.change_thresholds(values)
        if old == new:
            print("Progi bez zmian: "+thresholds_text(new))
        elif restarted:
            print(f"Strażnik działa ({new.words()}) z progami: "+thresholds_text(new))
        else:
            print("Zapisano progi na następny start: "+thresholds_text(new)+". Strażnik nie działa: hubi guard start")
        note = thresholds_note(new)
        if note:
            print(note[0].upper()+note[1:])
    elif command == "version":
        if not args.version:
            current = g.current_versions()
            for label, path in g.versions():
                print(f"{'*' if label in current else ' '} {label}  {path.name}")
            if not current:
                print("watchdog.sh nie odpowiada żadnej z tych wersji")
            return 0
        running = g.status(log_lines=0).running
        if not g.switch_version(args.version):
            print(f"watchdog.sh już jest wersją {args.version}.")
        elif running:
            print(f"Strażnik działa z wersją {args.version}.")
        else:
            print(f"watchdog.sh to teraz wersja {args.version}. Strażnik nie działa: hubi guard start")
    return 0


def notify(app, args):
    from . import notify as ntfy
    try:
        settings = ntfy.load(app.c.config_base, app.c.state_base)
        if not settings:
            raise ntfy.NotifyError(f"brak ustawień: zapisz url i topic w {app.c.config_base/'ntfy.toml'}")
        if not args.message.strip():
            raise ntfy.NotifyError("pusta wiadomość")
        copy = ntfy.is_copy(os.environ)
        if not args.force and not copy and ntfy.owner_present(os.environ):
            print("Nie wysłano: właściciel pisze teraz w tej sesji, zapytaj go tutaj.")
            return 0
        ntfy.send(settings, f"{ntfy.who(os.environ, copy)} pyta", args.message, click=ntfy.conversation_link(os.environ, copy))
    except ntfy.NotifyError as e:
        print(f"Hubi: nie wysłano na telefon: {e}", file=sys.stderr)
        return 2
    print("Wysłano na telefon właściciela.")
    return 0


def search(app, args):
    from . import search as se
    words = " ".join(args.words).strip()
    try:
        if args.on or args.off:
            if words:
                raise se.SearchError("--on i --off nie biorą słów")
            se.switch(app.c, args.on)
        elif args.show:
            if words:
                raise se.SearchError("--show nie bierze słów")
            for line in se.conversation(se.show(app.c, args.show, max(0, min(2 if args.n is None else args.n, 20))), args.show):
                print(line)
        elif not words:
            raise se.SearchError("podaj, czego szukać, np. hubi search \"limit Codexa\"")
        else:
            found, cut = se.find(app.c, words, mine=args.mine, everything=args.all, repo=args.repo, since=args.since,
                            count=max(1, min(10 if args.n is None else args.n, 200)))
            for line in se.lines(found):
                print(line)
            print("Pokaż miejsce: hubi search --show ID:NUMER" if found else "Nic nie znaleziono."
                  +(f" Sprawdź też nazwę repo: {args.repo}" if args.repo else ""))
            if cut:
                print("To słowo pada bardzo często, najstarsze miejsca pominięto; dodaj słowa, --repo albo --since.")
    except se.SearchError as e:
        print(f"Hubi: {e}", file=sys.stderr)
        return 2
    return 0


def main(argv=None):
    args = parser().parse_args(argv)
    from .tui import SignalExit, terminal
    try:
        if args.command is None:
            try:
                os.fstat(sys.stdin.fileno())
            except (AttributeError, OSError, ValueError):
                return 0  # A genuinely closed stdin is EOF, not a prompt error.
        # Also restore the terminal around noninteractive lifecycle/attach commands
        # invoked from a TTY. Signal exits unwind clone staging and terminal state.
        with terminal():
            return execute(args)
    except SignalExit as e:
        if e.code == 129:
            silence_hungup_output()
        return e.code
    except KeyboardInterrupt:
        return 130
    except Unavailable as e:
        # The session is absent or not running now: a tool may retry later.
        print("Hubi: "+pl(display(e)), file=sys.stderr)
        return 4
    except HubiError as e:
        if args.debug:
            traceback.print_exc()
        print("Hubi: "+pl(display(e)), file=sys.stderr)
        return 2
    except OSError as e:
        if e.errno in (errno.EIO, errno.EBADF, errno.EPIPE):
            silence_hungup_output()
            return 129
        if args.debug:
            traceback.print_exc()
        print(f"Hubi: {type(e).__name__}; operacja nie powiodła się. Uruchom `hubi doctor`.", file=sys.stderr)
        return 1
    except Exception as e:
        if args.debug:
            traceback.print_exc()
        logging.getLogger("hubi6").error("Unhandled exception type=%s", type(e).__name__)
        print(f"Hubi: {type(e).__name__}; operacja nie powiodła się. Uruchom `hubi doctor`.", file=sys.stderr)
        return 1


def silence_hungup_output():
    # Prevent CPython's final flush from replacing SIGHUP/129 with exit 120.
    fd = os.open(os.devnull, os.O_WRONLY)
    try:
        for stream in (sys.stdout, sys.stderr):
            try:
                os.dup2(fd, stream.fileno())
            except (AttributeError, OSError, ValueError):
                pass
    finally:
        os.close(fd)
