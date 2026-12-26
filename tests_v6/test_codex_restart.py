"""An update closes resting Codex sessions and brings them back; anything unclear leaves them alone.

npm and codex are the stand-ins of test_codex_update; the sessions here are a
small model of App. The lab test at the end uses real sessions in tmux."""
import datetime
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from hubi6 import autostart, codex_restart as rs, codex_update as cu
from hubi6.core.model import HubiError, State, key_id
from tests_v6.support import LAB, bootstrap, repo
from tests_v6.test_codex_update import Fake

C1, C2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
FIELD = ("\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n", 2, 0)
DRAFT = ("\x1b[1m›\x1b[0m zaczęty tekst\n", 2, 0)
CODEX = "/x/node_modules/@openai/codex/bin/codex"


class Background(unittest.TestCase):
    def test_codex_and_its_own_helper_are_no_work(self):
        self.assertIsNone(rs.background({10: (1, [CODEX, "--no-daemon"]), 11: (10, ["/x/codex-code-mode-host"])}, [], 10))
        self.assertIsNone(rs.background({9: (1, ["node", "/bin/codex"]), 10: (9, [CODEX, "--no-daemon"])}, [], 9))

    def test_a_program_left_running_is_work(self):
        for argv in (["npm", "run", "dev"], ["bwrap", "--ro-bind"], ["/x/codex-linux-sandbox", "sleep"], ["bash", "-lc", "make"], [CODEX, "exec", "zadanie"]):
            self.assertEqual(rs.background({10: (1, [CODEX]), 12: (10, argv)}, [["dart", "mcp-server"]], 10), os.path.basename(argv[0]))

    def test_mcp_servers_from_the_settings_and_their_children_are_no_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/".codex").mkdir()
            (Path(tmp)/".codex/config.toml").write_text('[mcp_servers.dart]\ncommand = "dart"\nargs = ["mcp-server"]\n[mcp_servers.web]\nurl = "https://x"\n')
            servers = rs.mcp_commands(tmp)
            self.assertEqual(rs.mcp_commands(tmp+"/none"), [])
        self.assertEqual(servers, [["dart", "mcp-server"]])
        tree = {10: (1, [CODEX]), 12: (10, ["/usr/bin/dart", "mcp-server"]), 13: (12, ["dartvm", "x"]), 14: (10, ["node", "/bin/dart", "mcp-server"])}
        self.assertIsNone(rs.background(tree, servers, 10))
        self.assertEqual(rs.background({**tree, 15: (10, ["dart", "run"])}, servers, 10), "dart")


class Model:
    """App with Codex sessions whose processes run the installed stand-in version."""
    def __init__(self, test):
        self.t, self.c, self.sessions, self.log, self.bad, self.serial = test, test.c, {}, [], set(), 0
        self.bound, self.locked = {}, []
        self.store = SimpleNamespace(conversation=self.bound.get)
        self.tmux = SimpleNamespace(in_mode=lambda pane: False, screen=lambda pane: self.sessions[pane].screen)

    def add(self, name, conversation=C1, turn="task_complete", ended=-10_000, **more):
        key = key_id("codex", "/r/ha", name)
        self.serial += 1
        file = Path(self.t.tmp.name)/f"{name}.jsonl"
        if not file.exists() and conversation:
            file.write_text(json.dumps({"type": "event_msg", "payload": {
                "type": turn, "turn_id": "t", "completed_at": self.t.clock[0]+ended, **more}})+"\n")
        if conversation:
            self.bound[key] = conversation
        w = SimpleNamespace(record=SimpleNamespace(kind="codex", key=key, id=f"{key}-{self.serial}", generation=str(self.serial), instance=name,
                                                   repo=SimpleNamespace(path="/r/ha")),
                            state=State.RUNNING, session=SimpleNamespace(pid=self.serial, pane=key, panes=1), unit=None,
                            screen=FIELD, file=str(file) if conversation else None, now=conversation, typed=-10_000, tree=None)
        self.sessions[key] = w
        self.t.running.append(self.serial)
        return w

    def runtime_snapshot(self):
        return SimpleNamespace(tmux_known=True, systemd_known=True, workloads=list(self.sessions.values()))

    def codex_file(self, w):
        return w.file

    def codex_conversation(self, w):
        return w.now

    def capture_conversations(self, workloads):
        pass

    def stop(self, identity, expected=None):
        w = next(w for w in self.sessions.values() if w.record.id == identity)
        self.log.append(("stop", w.record.instance, self.t.installed()))
        del self.sessions[w.record.key]
        if w.session.pid in self.t.running:
            self.t.running.remove(w.session.pid)

    def start(self, kind, repo, instance, resume, update_lock):
        self.locked.append(cu.installing(self.c) and not update_lock)
        version = self.t.installed()
        self.log.append(("start", instance, version, resume))
        old = self.sessions.get(key_id(kind, repo, instance))
        if old and old.state == State.EXITED:
            raise HubiError("Workload EXITED")
        w = self.add(instance, self.bound.get(key_id(kind, repo, instance)))
        if version in self.bad:
            w.state = State.EXITED
            self.t.running.remove(w.session.pid)
            raise HubiError("Workload failed or EXITED during startup")
        return w.record


class Sessions(Fake):
    def setUp(self):
        super().setUp()
        self.app, self.told, self.open = Model(self), [], []
        for name, value in (("requests", lambda c: self.open), ("last_stop", rs.last_stop)):
            p = mock.patch.object(rs, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(rs.autostart, "want", lambda app, record: app.log.append(("want", record.instance)))
        p.start()
        self.addCleanup(p.stop)

    def updater(self, **kw):
        def sleep(s):
            self.clock[0] += s
        sessions = rs.Sessions(self.app, now=lambda: self.clock[0], sleep=sleep, tell=self.told.append,
                               typed=lambda w: self.clock[0]+w.typed,
                               processes=lambda w: w.tree or {w.session.pid: (1, [CODEX])}, **kw)
        return cu.Updater(self.c, processes=lambda: list(self.running), now=lambda: self.clock[0], env=self.env, sessions=sessions)

    def test_a_resting_codex_is_closed_updated_and_brought_back(self):
        self.app.add("rev")
        self.app.add("nowy", conversation=None)
        s = self.updater().update()
        self.assertEqual((s["result"], self.installed()), ("updated", "0.180.0"))
        self.assertNotIn("restarting", s)
        self.assertEqual(self.app.log, [("stop", "rev", "0.178.0"), ("want", "rev"), ("stop", "nowy", "0.178.0"), ("want", "nowy"),
                                        ("start", "rev", "0.180.0", True), ("start", "nowy", "0.180.0", False)])
        self.assertEqual(self.app.locked, [True, True])                    # nobody can send or start in between
        self.assertEqual(self.told, [])

    def test_anything_in_the_way_keeps_every_session_and_says_why(self):
        def change(**kw):
            return lambda w: vars(w).update(kw)
        def request(w):
            self.open = [{"codex": {"repo": "/r/ha", "instance": "rev"}}]
        def rolled(w, **kw):
            Path(w.file).write_text(json.dumps({"type": "event_msg", "payload": {"turn_id": "t", "completed_at": self.clock[0]-9999, **kw}})+"\n")
        limit = {"type": "task_complete", "error": {"codex_error_info": "usage_limit_exceeded"}}
        for change_it, why in (
                (lambda w: rolled(w, type="task_started"), "pracuje"),
                (lambda w: Path(w.file).write_text("{}\n"), "pracuje"),
                (lambda w: rolled(w, **limit), "stoi na limicie"),
                (lambda w: rolled(w, type="task_complete", completed_at=self.clock[0]-60), "dopiero skończył"),
                (request, "ma zlecenie"),
                (lambda w: vars(w).update(tree={w.session.pid: (0, [CODEX]), 99: (w.session.pid, ["npm", "run", "dev"])}), "w tle (npm)"),
                (change(screen=DRAFT), "ma w polu tekst"),
                (change(typed=-60), "był niedawno używany"),
                (change(typed=-1_800_000_000), "był niedawno używany"),    # unknown: 0
                (change(typed=-1800, state=State.ATTACHED), "jest otwarty w terminalu"),
                (change(now=C2), "do której rozmowy"),
                (change(now=None, file=None), "do której rozmowy"),
                (lambda w: self.running.append(777), "poza sesjami Codexa w Hubi")):
            with self.subTest(why):
                self.tearDown()
                self.setUp()
                self.app.add("wolny", C2)
                change_it(self.app.add("rev"))
                s = self.updater().update()
                self.assertEqual((s["result"], self.installs(), self.app.log), ("waiting", [], []))
                self.assertIn(why, cu.summary(s)[1])
                self.assertNotIn("restarting", s)

    def test_attached_for_an_hour_without_a_key_counts_as_resting(self):
        vars(self.app.add("rev")).update(state=State.ATTACHED, typed=-3601)
        self.assertEqual(self.updater().update()["result"], "updated")

    def test_a_version_on_which_a_session_dies_is_undone(self):
        self.app.bad = {"0.180.0"}
        self.app.add("rev")
        self.app.add("drugi", C2)
        s = self.updater().update()
        self.assertEqual((s["result"], self.installed(), s["skipped"]), ("rolled_back", "0.178.0", ["0.180.0"]))
        self.assertIn("nie wstała na tej wersji", s["detail"])
        self.assertNotIn("restarting", s)
        self.assertEqual([x for x in self.app.log if x[0] == "start"][-2:], [("start", "rev", "0.178.0", True), ("start", "drugi", "0.178.0", True)])
        self.assertEqual({w.state for w in self.app.sessions.values()}, {State.RUNNING})

    def test_a_version_npm_cannot_install_still_brings_sessions_back(self):
        self.set(fail_install="0.180.0")
        self.app.add("rev")
        s = self.updater().update()
        self.assertEqual((s["result"], self.installed()), ("rolled_back", "0.178.0"))
        self.assertEqual(len(self.app.sessions), 1)
        self.assertNotIn("restarting", s)

    def test_a_run_cut_off_at_any_point_is_completed_by_the_next(self):
        for step in ("stop", "install", "bring_back"):
            with self.subTest(step):
                self.tearDown()
                self.setUp()
                self.app.add("rev")
                u = self.updater()
                if step == "stop":
                    real = self.app.stop
                    def die(*a, **kw):
                        real(*a, **kw)
                        raise KeyboardInterrupt
                    where = mock.patch.object(self.app, "stop", die)
                elif step == "install":
                    where = mock.patch.object(u, "try_version", side_effect=KeyboardInterrupt)
                else:
                    where = mock.patch.object(u.sessions, "bring_back", side_effect=KeyboardInterrupt)
                with where, self.assertRaises(KeyboardInterrupt):
                    u.update()
                self.assertEqual(self.app.sessions, {})
                self.assertEqual(len(cu.read_state(self.c)["restarting"]), 1)
                self.clock[0] += 600
                self.updater().auto()                                       # the timer, ten minutes later
                self.assertEqual(len(self.app.sessions), 1)
                self.assertNotIn("restarting", cu.read_state(self.c))
                self.assertNotIn("installing", cu.read_state(self.c))

    def test_a_new_version_that_kills_sessions_is_undone_after_a_cut_off_run_too(self):
        self.app.bad = {"0.180.0"}
        self.app.add("rev")
        u = self.updater()
        with mock.patch.object(u.sessions, "bring_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            u.update()
        self.updater().auto()
        self.assertEqual(self.installed(), "0.178.0")
        self.assertEqual({w.state for w in self.app.sessions.values()}, {State.RUNNING})

    def test_a_session_that_never_starts_is_told_once_and_tried_again_at_night_only(self):
        self.app.add("rev")
        with mock.patch.object(self.app, "start", side_effect=HubiError("tmux")) as start:
            s = self.updater().update()
            self.assertEqual((s["result"], self.installed()), ("updated", "0.180.0"))      # not the version's fault
            self.assertIn("jeszcze nie wstał", cu.summary(s)[1])
            for _ in range(5):
                self.clock[0] += 600
                self.updater().auto()
            self.assertEqual((start.call_count, len(self.told)), (rs.TRIES, 1))
        self.clock[0] += 86400
        self.updater().auto()
        self.assertEqual(len(self.app.sessions), 1)
        self.assertNotIn("restarting", cu.read_state(self.c))

    def test_a_failed_stop_brings_back_what_was_closed(self):
        self.app.add("rev")
        self.app.add("uparty", C2)
        real = self.app.stop
        def stop(identity, expected=None):
            if "uparty" in [w.record.instance for w in self.app.sessions.values() if w.record.id == identity]:
                raise HubiError("Scope did not stop; keeping metadata and session")
            real(identity, expected)
        with mock.patch.object(self.app, "stop", stop), mock.patch.object(
                self.app, "start", lambda kind, repo, name, **kw: name == "uparty" or Model.start(self.app, kind, repo, name, **kw)):
            s = self.updater().update()
        self.assertEqual((s["result"], self.installs()), ("waiting", []))
        self.assertIn("nie zatrzymał", cu.summary(s)[1])
        self.assertEqual(len(self.app.sessions), 2)

    def test_a_session_still_down_from_before_stays_on_the_list(self):
        self.app.add("stara")
        real = Model.start
        def start(kind, repo, name, **kw):
            if name == "stara":
                raise HubiError("tmux")
            return real(self.app, kind, repo, name, **kw)
        with mock.patch.object(self.app, "start", start):
            self.updater().update()
            self.set(latest="0.181.0")
            self.app.add("druga", C2)
            self.clock[0] += 86400
            s = self.updater().update()
        self.assertEqual((s["result"], self.installed()), ("updated", "0.181.0"))
        self.assertEqual([(e["instance"], e["tries"]) for e in s["restarting"]], [("stara", 3)])
        self.assertIn("ha/stara po aktualizacji jeszcze nie wstał", cu.summary(s)[1])
        self.assertEqual(len(self.told), 1)

    def test_an_interrupted_install_ends_though_the_sessions_run_again(self):
        """The host went down during npm and hubi6-restore started Codex: this once hung forever."""
        for broken in (False, True):
            with self.subTest(broken=broken):
                self.tearDown()
                self.setUp()
                w = self.app.add("rev", typed=-60)
                w.typed = -60
                (self.reg/"installed").unlink()
                cu.write_state(self.c, {"checked": self.clock[0], "available": "0.180.0", "detail": "0.178.0 → 0.180.0", **(
                    {"result": "broken", "broken": {"to": "0.178.0", "rejected": "0.180.0"}, "skipped": ["0.180.0"], "why": "x"} if broken else
                    {"result": "installing", "installing": {"action": "update", "from": "0.178.0", "to": "0.180.0", "at": 1}})})
                s = self.updater().auto()
                self.assertIn("był niedawno używany", cu.summary(s)[1])      # the menu says what it waits for
                self.assertEqual(self.app.log, [])
                w.typed = -10_000
                s = self.updater().auto()
                self.assertEqual((s["result"], self.installed()), ("rolled_back", "0.178.0"))
                self.assertEqual([x[:2] for x in self.app.log], [("stop", "rev"), ("want", "rev"), ("start", "rev")])
                self.assertFalse({"restarting", "why", "installing", "broken"} & set(s))

    def test_an_interrupted_install_that_is_whole_closes_nothing(self):
        self.app.add("rev")
        self.set(installed="0.180.0")
        cu.write_state(self.c, {"result": "installing", "checked": self.clock[0], "detail": "x",
                                "installing": {"action": "update", "from": "0.178.0", "to": "0.180.0", "at": 1}})
        self.assertEqual((self.updater().auto()["result"], self.app.log), ("updated", []))

    def test_a_session_that_dies_on_every_version_does_not_reject_the_new_one(self):
        self.app.bad = {"0.178.0", "0.180.0"}
        self.app.add("zepsuta")
        s = self.updater().update()
        self.assertEqual((s["result"], s["skipped"], self.installed()), ("waiting", [], "0.178.0"))
        self.assertIn("zepsuta nie wstaje na żadnej wersji", s["why"])
        self.clock[0] += 600
        s = self.updater().auto()
        self.assertEqual((s["result"], self.installed(), s.get("skipped")), ("updated", "0.180.0", []))
        self.assertEqual([e["instance"] for e in s["restarting"]], ["zepsuta"])

    def test_a_session_the_owner_stops_meanwhile_is_no_proof_and_stays_stopped(self):
        self.app.add("rev")
        real = self.app.start
        def start(kind, repo, name, **kw):
            record = real(kind, repo, name, **kw)
            self.app.stop(record.id)
            return record
        with mock.patch.object(self.app, "start", start):
            s = self.updater().update()
        self.assertEqual((s["result"], self.installed(), self.app.sessions, self.told), ("updated", "0.180.0", {}, []))
        self.assertNotIn("restarting", s)

    def test_someone_who_types_just_before_the_stop_keeps_the_session(self):
        self.app.add("rev")
        u = self.updater()
        real = u.sessions.ready
        def ready(pids):
            found = real(pids)
            found[0][0].screen = DRAFT
            return found
        with mock.patch.object(u.sessions, "ready", ready):
            s = u.update()
        self.assertEqual((s["result"], self.installs(), [x for x in self.app.log if x[0] == "stop"]), ("waiting", [], []))
        self.assertIn("ma w polu tekst", s["why"])

    def test_a_dialog_after_the_restart_is_told_not_undone(self):
        self.app.add("rev")
        real = self.app.add
        with mock.patch.object(self.app, "add", lambda *a, **kw: vars(real(*a, **kw)).update(screen=DRAFT) or self.app.sessions[key_id("codex", "/r/ha", "rev")]):
            s = self.updater().update()
        self.assertEqual(s["result"], "updated")
        self.assertIn("może czekać na Twój wybór", self.told[0])

    def at(self, hour, minute=0, day=10):
        self.clock[0] = datetime.datetime(2027, 1, day, hour, minute, tzinfo=ZoneInfo("Europe/Warsaw")).timestamp()

    def test_once_a_night_then_every_run_until_it_worked(self):
        self.at(3, 50)
        self.updater().update()
        self.assertEqual(self.installed(), "0.180.0")
        self.set(latest="0.181.0")
        self.assertIsNone(self.updater().auto())                            # nothing before 4:00
        self.at(4)
        w = self.app.add("rev", typed=0)
        w.typed = -60
        self.assertEqual(self.updater().auto()["result"], "waiting")
        self.set(latest="0.182.0")                                          # a retry does not ask npm again
        self.at(4, 10)
        self.assertEqual(self.updater().auto()["result"], "waiting")
        self.at(9, 30)
        w.typed = -10_000
        self.assertEqual((self.updater().auto()["result"], self.installed()), ("updated", "0.181.0"))
        self.at(9, 40)
        self.assertIsNone(self.updater().auto())
        self.at(4, 0, day=11)
        (self.reg/"latest").rename(self.reg/"away")                          # npm does not answer at 4:00
        self.assertEqual(self.updater().auto()["result"], "failed")
        (self.reg/"away").rename(self.reg/"latest")
        self.at(4, 10, day=11)
        self.assertIsNotNone(self.updater().auto())


@unittest.skipUnless(LAB, "sessions in tmux only under the disposable UID")
class RealSessions(Fake):
    """The real App, tmux and scopes; npm and codex --version are stand-ins."""
    def test_sessions_come_back_in_their_conversations_and_a_message_waits(self):
        import threading
        from tests_v6.test_conversation import codex_file
        from tests_v6.test_runtime import wait_for
        app = bootstrap()
        path = repo("codex-restart")
        file = codex_file(Path.home()/".codex/sessions/2026/12/26", C1, str(path))
        with open(file, "a") as f:
            f.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t", "completed_at": 1}})+"\n")
        first = app.start("codex", str(path), "rev")
        app.store.bind_conversation(first, C1)
        self.addCleanup(lambda: [app.stop(w.record.id) for w in app.runtime_snapshot().workloads if w.record.repo.path == str(path)])
        self.c = SimpleNamespace(**{**{k: getattr(app.c, k) for k in ("state_base", "home")}, "agents": self.c.agents})
        cu.state_path(app.c).unlink(missing_ok=True)

        def processes():
            return [p for w in app.runtime_snapshot().workloads if w.record.repo.path == str(path) and w.state == State.RUNNING
                    for p in rs.scope_processes(w)]
        sessions = rs.Sessions(app, typed=lambda w: 1, tell=self.fail)
        u = cu.Updater(self.c, processes=processes, env=self.env, sessions=sessions)
        sent, real = [], u.try_version

        def slow(version):                                                  # a message comes while the session is closed
            t = threading.Thread(target=lambda: sent.append(app.send("codex", str(path), "rev", "w trakcie").record.id))
            t.start()
            self.addCleanup(t.join)
            self.assertEqual(processes(), [])
            return real(version)
        with mock.patch.object(rs, "input_empty", lambda *a: True), mock.patch.object(rs, "SETTLE", .2), \
                mock.patch.object(u, "try_version", slow):
            s = u.update()
        self.assertEqual((s["result"], self.installed()), ("updated", "0.180.0"), s)
        now, = [w for w in app.runtime_snapshot().workloads if w.record.repo.path == str(path)]
        self.assertNotEqual(now.record.id, first.id)
        self.assertEqual(now.state, State.RUNNING)
        self.assertEqual(app.store.conversation(now.record.key), C1)
        self.assertIn(now.record.key, autostart.load(app.c))
        self.assertEqual(wait_for(lambda: sent), [now.record.id])           # it reached the new session
        args = Path(f"/proc/{now.session.pid}/cmdline").read_bytes().split(b"\0")
        self.assertEqual(args[-3:-1], [b"resume", C1.encode()])
