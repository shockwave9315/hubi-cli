"""Sessions come back after a host restart: the wanted list and the restore pass, on fakes."""
import contextlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from hubi6 import autostart
from hubi6.core.model import HubiError, State, key_id


class FakeConfig:
    def __init__(self, base):
        self.state_base = base/"state"
        self.home = base/"home"
        self.config_base = base/"config"
        self.agents = {"claude": ["claude"], "codex": ["codex"], "terminal": ["bash"]}

    def prepare(self):
        self.state_base.mkdir(parents=True, exist_ok=True)


def record(kind, repo, instance):
    return SimpleNamespace(kind=kind, repo=SimpleNamespace(path=str(repo)), instance=instance,
                           key=key_id(kind, str(repo), instance), generation="a"*16, phase="running")


class FakeApp:
    def __init__(self, base):
        self.c = FakeConfig(base)
        self.store = SimpleNamespace(lock=lambda key: contextlib.nullcontext(), path=lambda r: r, load=lambda r: r)
        self.workloads, self.started, self.fail, self.down = [], [], set(), 0

    def runtime_snapshot(self):
        if self.down:
            self.down -= 1
            raise HubiError("Runtime unavailable or unowned; run hubi doctor")
        return SimpleNamespace(workloads=self.workloads)

    def anchored(self, snapshot):
        return snapshot

    def claude_statuses(self, workloads):
        """Each workload's `says` is what its status file holds at consecutive reads (the last one stays)."""
        out = {}
        for w in workloads:
            status = w.says.pop(0) if len(w.says) > 1 else w.says[0]
            if status:
                out[w.record.id] = status
        return out

    def start(self, kind, repo, instance, resume=False, *, restoring=False):
        if restoring and key_id(kind, repo, instance) not in autostart.load(self.c):
            return None
        if instance in self.fail:
            raise HubiError("Agent executable unavailable: x")
        self.started.append((kind, repo, instance, resume))
        return SimpleNamespace(id=f"id-{instance}")


class WantedBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.app = FakeApp(base)
        self.repo = base/"repos/praca"
        self.repo.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, kind, instance, repo=None):
        r = record(kind, repo or self.repo, instance)
        autostart.want(self.app, r)
        return r


class Wanted(WantedBase):
    def test_start_adds_stop_forgets(self):
        a, b = self.add("claude", "master"), self.add("codex", "primary")
        self.assertEqual(set(autostart.load(self.app.c)), {a.key, b.key})
        autostart.forget(self.app, [a.key], stopping=lambda: False)
        self.assertEqual(set(autostart.load(self.app.c)), {b.key})

    def test_unreadable_list_is_empty_never_an_error(self):
        self.app.c.prepare()
        for text in ("nie json", "[]", '{"k": 1}', '{"k": {"kind": 1}}'):
            autostart.path(self.app.c).write_text(text)
            self.assertEqual(autostart.load(self.app.c), {}, text)

    def test_restore_resumes_agents_and_starts_terminals_anew(self):
        self.add("claude", "master")
        self.add("codex", "primary")
        self.add("terminal", "primary")
        started, failed = autostart.restore(self.app, pause=0, say=lambda _: None, stopping=lambda: False)
        self.assertEqual((len(started), failed), (3, []))
        self.assertEqual(sorted((k, i, res) for k, _, i, res in self.app.started),
                         [("claude", "master", True), ("codex", "primary", True), ("terminal", "primary", False)])

    def test_an_entry_from_before_generations_can_still_be_restored(self):
        r = self.add("terminal", "old")
        entries = autostart.load(self.app.c)
        del entries[r.key]["generation"]
        autostart._save(self.app.c, entries)
        self.assertEqual(autostart.restore(self.app, pause=0, say=lambda _: None), (["id-old"], []))

    def test_running_sessions_are_left_alone(self):
        a = self.add("claude", "master")
        self.add("claude", "1")
        self.app.workloads = [SimpleNamespace(record=a, state=State.ATTACHED)]
        autostart.restore(self.app, pause=0, say=lambda _: None, stopping=lambda: False)
        self.assertEqual([i for _, _, i, _ in self.app.started], ["1"])

    def exited(self, r, status, signal=None):
        return SimpleNamespace(record=r, state=State.EXITED, session=SimpleNamespace(exit_status=status, exit_signal=signal))

    def test_an_agent_closed_with_exit_does_not_come_back(self):
        a = self.add("claude", "master")
        t = self.add("terminal", "primary")
        self.app.workloads = [self.exited(a, 0), self.exited(t, 1)]     # a terminal: any status of its own exit
        autostart.restore(self.app, pause=0, say=lambda _: None, stopping=lambda: False)
        self.assertEqual(self.app.started, [])
        self.assertEqual(autostart.load(self.app.c), {})

    def test_killed_or_crashed_sessions_stay_and_come_back(self):
        # Review restore A: systemd's SIGTERM at shutdown must never empty the list.
        a, b, t = self.add("claude", "a"), self.add("codex", "b"), self.add("terminal", "t")
        snapshot = SimpleNamespace(workloads=[self.exited(a, None, "TERM"), self.exited(b, 143), self.exited(t, 0, "HUP")])
        autostart.prune(self.app, snapshot, stopping=lambda: False)
        self.assertEqual(set(autostart.load(self.app.c)), {a.key, b.key, t.key})

    def test_nothing_is_dropped_while_the_host_shuts_down(self):
        a = self.add("claude", "a")
        autostart.prune(self.app, SimpleNamespace(workloads=[self.exited(a, 0)]), stopping=lambda: True)
        autostart.forget(self.app, [a.key], stopping=lambda: True)
        self.assertEqual(set(autostart.load(self.app.c)), {a.key})

    def test_a_delayed_exit_keeps_the_new_generation(self):
        old = self.add("terminal", "work")
        new = record("terminal", self.repo, "work")
        new.generation = "b"*16
        autostart.want(self.app, new)
        autostart.prune(self.app, SimpleNamespace(workloads=[self.exited(old, 0)]), stopping=lambda: False)
        self.assertEqual(autostart.load(self.app.c)[old.key]["generation"], new.generation)

    def test_prune_checks_the_receipt_after_a_start_fails(self):
        r = self.add("terminal", "old")
        entry = autostart.load(self.app.c)[r.key]
        del entry["generation"]
        autostart._save(self.app.c, {r.key: entry})
        self.app.store.load = lambda r: SimpleNamespace(phase="launching")
        autostart.prune(self.app, SimpleNamespace(workloads=[self.exited(r, 1)]), stopping=lambda: False)
        self.assertEqual(autostart.load(self.app.c), {r.key: entry})

    def test_shutdown_is_read_from_system_and_user_manager(self):
        answers = {("systemctl", "is-system-running"): "running", ("systemctl", "--user", "is-system-running"): "stopping"}
        run = lambda argv, **kw: SimpleNamespace(stdout=answers[tuple(argv)]+"\n")
        self.assertTrue(autostart.shutting_down(run))
        answers[("systemctl", "--user", "is-system-running")] = "degraded"
        self.assertFalse(autostart.shutting_down(run))
        answers[("systemctl", "--user", "is-system-running")] = "unknown"
        self.assertTrue(autostart.shutting_down(run))
        with mock.patch.object(autostart.subprocess, "run", side_effect=OSError("No bus")) as unavailable:
            self.assertTrue(autostart.shutting_down(unavailable))

    def test_one_broken_session_never_stops_the_others(self):
        self.add("claude", "a")
        self.add("claude", "b")
        start = self.app.start
        def flaky(kind, repo, instance, resume=False, **kw):
            if instance == "a":
                raise OSError(28, "No space left on device")
            return start(kind, repo, instance, resume, **kw)
        self.app.start = flaky
        started, failed = autostart.restore(self.app, pause=0, say=lambda _: None, stopping=lambda: False)
        self.assertEqual((len(started), len(failed)), (1, 1))

    def test_missing_repository_is_dropped_failure_is_kept(self):
        self.add("claude", "gone", self.repo.parent/"usuniete")
        bad = self.add("claude", "bad")
        said = []
        started, failed = autostart.restore(self.app, pause=0, say=said.append, stopping=lambda: False)
        self.app.fail = {"bad"}
        self.app.started.clear()
        started, failed = autostart.restore(self.app, pause=0, say=said.append, stopping=lambda: False)
        self.assertEqual(failed, [bad.key])
        self.assertEqual(set(autostart.load(self.app.c)), {bad.key})      # tried again at the next restart
        self.assertTrue(any("katalogu już nie ma" in s for s in said))

    def test_foreign_entries_are_never_acted_on(self):
        self.app.c.prepare()
        autostart.path(self.app.c).write_text('{"0123456789abcdef0123": {"kind": "terminal", "repo": "%s", "instance": "x"}}' % self.repo)
        autostart.restore(self.app, pause=0, say=lambda _: None, stopping=lambda: False)
        self.assertEqual(self.app.started, [])

    def test_waits_for_the_runtime_at_boot_then_gives_up(self):
        self.add("claude", "master")
        self.app.down = 2
        started, _ = autostart.restore(self.app, pause=0, sleep=lambda _: None, say=lambda _: None, stopping=lambda: False)
        self.assertEqual(len(started), 1)
        self.app.down = 10**6
        with self.assertRaises(HubiError):
            autostart.restore(self.app, wait=0, pause=0, sleep=lambda _: None, say=lambda _: None, stopping=lambda: False)


class WaitForServices(WantedBase):
    """restore.toml: Claude comes back once its services answer; the rest at once."""
    def restore(self, services, **kw):
        self.said = []
        return autostart.restore(self.app, pause=0, sleep=lambda _: None, say=self.said.append, stopping=lambda: False, services=services, **kw)

    def configure(self, text='wait_for = ["http://192.168.1.10:8123/api/mcp"]\nlimit = 90\n'):
        self.app.c.config_base.mkdir(exist_ok=True)
        (self.app.c.config_base/"restore.toml").write_text(text)

    def test_codex_and_terminals_first_then_one_wait_then_claude(self):
        self.configure()
        self.add("claude", "a"), self.add("codex", "x"), self.add("claude", "b"), self.add("terminal", "t")
        waits = []
        def services(c, settings, **kw):
            waits.append((settings.urls, settings.limit, [i for _, _, i, _ in self.app.started]))
            return settings.urls                        # it never answered: Claude comes back all the same
        started, failed = self.restore(services)
        self.assertEqual(waits, [(["http://192.168.1.10:8123/api/mcp"], 90, ["x", "t"])])
        self.assertEqual([i for _, _, i, _ in self.app.started], ["x", "t", "a", "b"])
        self.assertEqual((len(started), failed), (4, []))

    def test_without_the_file_nothing_waits_and_the_order_stays(self):
        self.add("claude", "a"), self.add("codex", "x"), self.add("claude", "b")
        self.restore(lambda *a, **k: self.fail("waited"))
        self.assertEqual([i for _, _, i, _ in self.app.started], ["a", "x", "b"])

    def test_no_wait_when_no_claude_session_is_missing(self):
        self.configure()
        a = self.add("claude", "a")
        self.add("codex", "x")
        self.app.workloads = [SimpleNamespace(record=a, state=State.RUNNING)]
        self.restore(lambda *a, **k: self.fail("waited"))
        self.assertEqual([i for _, _, i, _ in self.app.started], ["x"])

    def test_what_the_owner_did_during_the_wait_counts(self):
        self.configure()
        a, b = self.add("claude", "a"), self.add("claude", "b")
        self.add("claude", "c")
        def services(*args, **kw):
            self.app.workloads = [SimpleNamespace(record=a, state=State.ATTACHED, says=["idle"])]      # started by hand
            autostart.forget(self.app, [b.key], stopping=lambda: False)                 # not wanted any more
            return []
        self.restore(services)
        self.assertEqual([i for _, _, i, _ in self.app.started], ["c"])

    def test_a_session_started_and_closed_during_the_wait_is_dropped(self):
        self.configure()
        a = self.add("claude", "a")
        self.add("claude", "b")
        def services(*args, **kw):
            self.app.workloads = [SimpleNamespace(record=a, state=State.EXITED, session=SimpleNamespace(exit_status=0, exit_signal=None))]
        started, failed = self.restore(services)
        self.assertEqual(([i for _, _, i, _ in self.app.started], failed), (["b"], []))
        self.assertNotIn(a.key, autostart.load(self.app.c))

    def test_an_error_in_the_wait_never_holds_the_sessions_back(self):
        self.configure()
        self.add("claude", "a")
        def services(*args, **kw):
            raise RuntimeError("coś nowego")
        started, failed = self.restore(services)
        self.assertEqual((len(started), failed), (1, []))
        self.assertTrue(any("RuntimeError: coś nowego" in s for s in self.said), self.said)

    def test_a_wrong_file_never_holds_the_sessions_back(self):
        self.configure("wait_for = 7\n")
        self.add("claude", "a")
        started, failed = self.restore(lambda *a, **k: self.fail("waited"))
        self.assertEqual((len(started), failed), (1, []))
        self.assertIn("nie czekam na żadną usługę", self.said[0])


class Asking(unittest.TestCase):
    def test_restored_session_on_a_dialog_is_named_never_answered(self):
        app = FakeApp(Path(tempfile.mkdtemp()))
        ha = SimpleNamespace(id="id-ha", kind="claude", instance="ha", repo=SimpleNamespace(path="/r/ha"))
        tv = SimpleNamespace(id="id-tv", kind="claude", instance="tv", repo=SimpleNamespace(path="/r/tv"))
        app.workloads = [SimpleNamespace(record=ha, state=State.RUNNING, says=["waiting"]),
                         SimpleNamespace(record=tv, state=State.RUNNING, says=["idle"])]
        said = []
        self.assertEqual(autostart.report_asking(app, ["id-ha", "id-tv"], sleep=lambda _: None, say=said.append), ["id-ha"])
        self.assertEqual(said, ["czeka na Twój wybór: claude /r/ha ha (okno Claude w tej sesji)"])

    def report(self, *says, **kw):
        app = FakeApp(Path(tempfile.mkdtemp()))
        for i, words in enumerate(says):
            record = SimpleNamespace(id=f"id{i}", kind="claude", instance=f"s{i}", repo=SimpleNamespace(path="/r/x"))
            app.workloads.append(SimpleNamespace(record=record, state=State.RUNNING, says=list(words)))
        naps = []
        found = autostart.report_asking(app, [w.record.id for w in app.workloads], sleep=naps.append, say=lambda _: None, **kw)
        return found, len(naps)

    def test_a_later_dialog_is_not_missed(self):
        self.assertEqual(self.report(["waiting"], [None, "waiting"])[0], ["id0", "id1"])
        self.assertEqual(self.report(["waiting"], ["idle", "waiting"])[0], ["id0", "id1"])

    def test_no_waiting_once_every_session_has_settled(self):
        self.assertEqual(self.report(["idle"], ["busy"]), ([], 1))

    def test_a_session_without_a_status_ends_at_the_limit(self):
        self.assertEqual(self.report(["waiting"], [None], wait=0), (["id0"], 0))

    def test_nothing_started_nothing_to_wait_for(self):
        app = FakeApp(Path(tempfile.mkdtemp()))
        self.assertEqual(autostart.report_asking(app, [], sleep=lambda _: 1/0), [])


class Unit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.app = FakeApp(base)
        self.bin = base/"bin"
        self.bin.mkdir()
        for name in ("hubi6", "claude", "codex", "bash"):
            (self.bin/name).write_text("#!/bin/sh\n")
            (self.bin/name).chmod(0o755)
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def fake_run(self, argv, check=False):
        self.calls.append(argv)

    def is_enabled(self, state="enabled"):
        run = mock.Mock(return_value=SimpleNamespace(stdout=state+"\n", returncode=int(state == "disabled")))
        return autostart.enabled(self.app.c, run=run)

    def test_unit_starts_after_the_runtime_with_the_owners_path_only_at_boot(self):
        autostart.switch(self.app, True, run=self.fake_run, path=str(self.bin))
        text = autostart.unit_path(self.app.c).read_text()
        for line in ("After=hubi6-tmux.service", "Wants=hubi6-tmux.service",
                     f"ExecStart=/bin/bash -lc 'exec {self.bin}/hubi6 restore now'", "WantedBy=default.target", "Type=oneshot"):
            self.assertIn(line, text)
        self.assertIn(["systemctl", "--user", "enable", "hubi6-restore.service"], self.calls)
        self.assertFalse(any("--now" in c for c in self.calls))           # enabling never starts sessions now
        self.assertTrue(self.is_enabled())
        self.assertFalse(self.is_enabled("disabled"))
        self.assertFalse(self.is_enabled("enabled-runtime"))
        autostart.switch(self.app, False, run=self.fake_run)
        self.assertFalse(autostart.enabled(self.app.c))

    def test_the_path_comes_from_a_login_shell(self):
        calls = []
        def run(argv, **kw):
            calls.append(argv)
            return SimpleNamespace(returncode=0, stdout=str(self.bin)+"\n")
        self.assertEqual(autostart.login_path(self.app.c, run), str(self.bin))
        self.assertEqual(calls[0][:2], ["env", "-i"])
        self.assertIn("-lc", calls[0])
        self.assertNotIn("-i", calls[0][2:])                   # never interactive: no menu

    def test_refuses_a_path_without_the_agents(self):
        (self.bin/"codex").unlink()
        shell = str(self.bin.parent/"shell")
        Path(shell).mkdir()
        (Path(shell)/"codex").write_text("#!/bin/sh\n")
        (Path(shell)/"codex").chmod(0o755)
        with mock.patch.dict("os.environ", PATH=shell):        # here it works, after a restart it would not
            with self.assertRaisesRegex(HubiError, "login shell PATH: codex"):
                autostart.switch(self.app, True, run=self.fake_run, path=str(self.bin))
        self.assertFalse(autostart.enabled(self.app.c))

    def test_one_agent_is_enough_unless_the_other_has_a_session_to_bring_back(self):
        (self.bin/"codex").unlink()
        with mock.patch.dict("os.environ", PATH=str(self.bin)):
            autostart.switch(self.app, True, run=self.fake_run, path=str(self.bin))
            self.assertTrue(self.is_enabled())
            autostart.switch(self.app, False, run=self.fake_run)
            with mock.patch.object(autostart, "load", return_value={"k": {"kind": "codex"}}):
                with self.assertRaisesRegex(HubiError, "login shell PATH: codex"):
                    autostart.switch(self.app, True, run=self.fake_run, path=str(self.bin))


if __name__ == "__main__":
    unittest.main()
