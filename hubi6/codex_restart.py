"""An update closes Codex sessions that rest, and brings each back in its own conversation.

codex_update replaces the program a running Codex uses, so no Codex may run
meanwhile. A Codex kept open day and night would then never be updated. This
decides whether every running Codex can be closed now, closes them, and starts
them again.

A session is closed only when nothing would be lost (`obstacle`): no turn runs,
nothing works in the background, no other session waits for its answer, it is
not stopped at a limit (codex_resume starts it again), its input field is empty
and nobody has typed there for a while. One session that is not ready keeps all
of them running, and the reason is shown in the menu. A Codex outside Hubi's
sessions is never touched.

The list of closed sessions is saved in the update's state before the first one
is stopped, and they stay on the list for a host restart: a run cut short is
completed by the next one. All of it happens under the exclusive update lock;
sending to a Codex waits for the same lock (App.send), so no message can land
between the look and the stop.
"""
import os
from pathlib import Path
import time
import tomllib

from . import autostart, notify
from .codex_reply import requests
from .codex_resume import input_empty, label, last_stop, last_turn_event, push
from .core.model import HubiError, State, key_id

LIVE = (State.RUNNING, State.ATTACHED)
QUIET = 900                     # nothing typed and no turn ended for so long
QUIET_ATTACHED = 3600           # someone has that session open in a terminal
READY = 60                      # a restarted Codex shows its input field within
SETTLE = 3                      # and still runs so much later
TRIES = 3                       # starts in a row; after that only once a night
OWN = {"codex", "codex-code-mode-host"}


def scope_processes(w, proc=Path("/proc"), cgroups=Path("/sys/fs/cgroup")):
    """{pid: (parent, argv)} of a session's own scope, None when it cannot be told."""
    if not w.unit or not w.unit.cgroup.endswith("/"+w.record.scope):
        return None
    found = {}
    for procs in (cgroups/w.unit.cgroup.lstrip("/")).rglob("cgroup.procs"):
        try:
            pids = [int(p) for p in procs.read_text().split()]
        except OSError:
            return None
        for pid in pids:
            try:
                argv = [a.decode(errors="replace") for a in (proc/str(pid)/"cmdline").read_bytes().split(b"\0") if a]
                parent = int((proc/str(pid)/"stat").read_text().rpartition(")")[2].split()[1])
            except (OSError, ValueError, IndexError):
                continue                                # ended meanwhile
            found[pid] = (parent, argv)
    return found or None


def mcp_commands(home):
    """The commands of the MCP servers in Codex's settings: they run as long as Codex does."""
    try:
        servers = tomllib.loads((Path(home)/".codex/config.toml").read_text()).get("mcp_servers", {})
        return [[str(s["command"]), *map(str, s.get("args", []))] for s in servers.values() if isinstance(s, dict) and "command" in s]
    except (OSError, ValueError, AttributeError, TypeError):
        return []


def background(processes, servers):
    """The name of a program Codex left running (a server, a build), None when there is none."""
    def server(argv):
        # An interpreter may stand in front: `npx x` runs as `node /…/npx x`.
        return any(argv[i:i+len(s)] == s or [os.path.basename(argv[i]), *argv[i+1:i+len(s)]] == [os.path.basename(s[0]), *s[1:]]
                   for s in servers for i in (0, 1) if len(argv) >= i+len(s))
    for pid, (parent, argv) in sorted(processes.items()):
        if not argv or os.path.basename(argv[0]) in OWN:
            continue
        seen, at = set(), pid
        while at in processes and at not in seen and not server(processes[at][1]):
            seen.add(at)
            at = processes[at][0]
        if at not in processes or at in seen:           # neither an MCP server nor its child
            return os.path.basename(argv[0])[:40]
    return None


class Sessions:
    """The running Codex sessions, for one update."""

    def __init__(self, app, *, quiet=QUIET, attached=QUIET_ATTACHED, now=time.time, sleep=time.sleep, typed=None, tell=None,
                 processes=scope_processes):
        self.app, self.quiet, self.attached, self.now, self.sleep, self.processes = app, quiet, attached, now, sleep, processes
        self.typed = typed or (lambda w: notify.last_key({"HUBI6_PID": str(w.session.pid)}))
        self.tell = tell or (lambda text: push(app.c, text))

    def running(self):
        s = self.app.runtime_snapshot()
        if not s.tmux_known or not s.systemd_known:
            raise HubiError("Runtime state UNKNOWN; cannot resolve the pane")
        return [w for w in s.workloads if w.record.kind == "codex" and w.state in LIVE and w.session]

    def ready(self, pids):
        """(sessions to close, None) or ([], why not now). pids: every Codex process of this user."""
        waiting = {key_id("codex", r["codex"]["repo"], r["codex"]["instance"]) for r in requests(self.app.c)}
        found, inside = self.running(), set()
        for w in found:
            processes = self.processes(w)
            why = "nie widać jej procesów" if processes is None else self.obstacle(w, processes, w.record.key in waiting)
            if why:
                return [], f"{label(w.record)} {why}"
            inside |= set(processes)
        if set(pids)-inside:
            return [], "działa też Codex uruchomiony poza sesjami Codexa w Hubi"
        return found, None

    def obstacle(self, w, processes, asked):
        """Why closing this session now would lose something, or None."""
        app = self.app
        if asked:
            return "ma zlecenie od innej sesji"
        file, conversation = app.codex_file(w), app.codex_conversation(w)
        if file:
            last = last_turn_event(file)
            if not last or last.get("type") == "task_started":
                return "pracuje"
            if last_stop(file):
                return "stoi na limicie albo na przeciążonym modelu"
            ended = last.get("completed_at")
            if self.now()-(ended if type(ended) in (int, float) else os.stat(file).st_mtime) < self.quiet:
                return "dopiero skończył pracę"
        work = background(processes, mcp_commands(app.c.home))
        if work:
            return f"ma coś uruchomionego w tle ({work})"
        if w.session.panes != 1:
            return "ma dodatkowe panele"
        typed = self.typed(w)
        if not typed or self.now()-typed < (self.attached if w.state == State.ATTACHED else self.quiet):
            return "jest otwarty w terminalu" if w.state == State.ATTACHED else "był niedawno używany"
        if app.tmux.in_mode(w.session.pane) or not input_empty(*app.tmux.screen(w.session.pane)):
            return "ma w polu tekst albo okno wyboru"
        app.capture_conversations([w])
        bound = app.store.conversation(w.record.key)
        if bound != conversation if conversation else bool(bound) and not file:
            return "nie wiadomo, do której rozmowy ma wrócić"
        return None

    def entries(self, found):
        return [{"repo": w.record.repo.path, "instance": w.record.instance, "tries": 0,
                 "conversation": self.app.store.conversation(w.record.key)} for w in found]

    def close(self, found):
        """Stop them; still wanted, so a host restart in between brings them back too."""
        for w in found:
            self.app.stop(w.record.id, expected=w.record.generation)
            autostart.want(self.app, w.record)

    def bring_back(self, entries, *, due=True):
        """Start each again. Returns (entries that did not come back, names of those whose Codex ended by itself)."""
        left, ended = [], []
        for e in entries:
            name = Path(e["repo"]).name+("" if e["instance"] == "primary" else "/"+e["instance"])
            if e["tries"] >= TRIES and not due:
                left.append(e)
                continue
            try:
                outcome = self.start(e)
            except (HubiError, OSError) as err:
                outcome = f"nie wstał: {err}"
            if outcome in ("up", "asks"):
                if outcome == "asks":
                    self.tell(f"Codex {name} po aktualizacji nie pokazuje pustego pola, może czekać na Twój wybór. Zajrzyj do niego.")
                continue
            if outcome == "ended":
                ended.append(name)
            e = {**e, "tries": e["tries"]+1}
            if e["tries"] == TRIES:
                self.tell(f"Codex {name} po aktualizacji nie wstał mimo {TRIES} prób. Uruchom go w menu Hubi.")
            left.append(e)
        return left, ended

    def find(self, e):
        key = key_id("codex", e["repo"], e["instance"])
        return next((w for w in self.app.runtime_snapshot().workloads if w.record.key == key), None)

    def start(self, e):
        """"up", "asks" (it runs, but shows no empty field) or "ended"."""
        app = self.app
        old = self.find(e)
        if old and old.state == State.EXITED:            # a failed try: the update itself closed the session before
            app.stop(old.record.id, expected=old.record.generation)
        try:
            app.start("codex", e["repo"], e["instance"], resume=bool(e["conversation"]), update_lock=False)
        except HubiError:
            w = self.find(e)
            if w and w.state == State.EXITED:
                return "ended"
            raise
        end = self.now()+READY
        while True:
            w = self.find(e)
            if not w or w.state not in LIVE or not w.session:
                return "ended"
            if input_empty(*app.tmux.screen(w.session.pane)):
                self.sleep(SETTLE)
                w = self.find(e)
                return "up" if w and w.state in LIVE else "ended"
            if self.now() >= end:
                return "asks"
            self.sleep(1)

    def close_again(self, entries):
        """Stop the sessions just started, before the way back to the old version."""
        for e in entries:
            w = self.find(e)
            if w:
                self.app.stop(w.record.id, expected=w.record.generation)
                autostart.want(self.app, w.record)
