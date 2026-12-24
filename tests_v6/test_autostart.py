"""Sessions come back after a host restart: the wanted list and the restore pass, on fakes."""
import contextlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from hubi6 import autostart
from hubi6.core.model import HubiError, State, key_id


class FakeConfig:
    def __init__(self, base):
        self.state_base = base/"state"
        self.home = base/"home"
        self.agents = {"claude": ["claude"], "codex": ["codex"], "terminal": ["bash"]}

    def prepare(self):
        self.state_base.mkdir(parents=True, exist_ok=True)


def record(kind, repo, instance):
    return SimpleNamespace(kind=kind, repo=SimpleNamespace(path=str(repo)), instance=instance, key=key_id(kind, str(repo), instance))


class FakeApp:
    def __init__(self, base):
        self.c = FakeConfig(base)
        self.store = SimpleNamespace(lock=lambda key: contextlib.nullcontext())
        self.workloads, self.started, self.fail, self.down = [], [], set(), 0

    def runtime_snapshot(self):
        if self.down:
            self.down -= 1
            raise HubiError("Runtime unavailable or unowned; run hubi doctor")
        return SimpleNamespace(workloads=self.workloads)

    def anchored(self, snapshot):
        return snapshot

    def start(self, kind, repo, instance, resume=False):
        if instance in self.fail:
            raise HubiError("Agent executable unavailable: x")
        self.started.append((kind, repo, instance, resume))
        return SimpleNamespace(id=f"id-{instance}")


class Wanted(unittest.TestCase):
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

    def test_start_adds_stop_forgets(self):
        a, b = self.add("claude", "master"), self.add("codex", "primary")
        self.assertEqual(set(autostart.load(self.app.c)), {a.key, b.key})
        autostart.forget(self.app, [a.key])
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
        started, failed = autostart.restore(self.app, pause=0, say=lambda _: None)
        self.assertEqual((len(started), failed), (3, []))
        self.assertEqual(sorted((k, i, res) for k, _, i, res in self.app.started),
                         [("claude", "master", True), ("codex", "primary", True), ("terminal", "primary", False)])

    def test_running_sessions_are_left_alone(self):
        a = self.add("claude", "master")
        self.add("claude", "1")
        self.app.workloads = [SimpleNamespace(record=a, state=State.ATTACHED)]
        autostart.restore(self.app, pause=0, say=lambda _: None)
        self.assertEqual([i for _, _, i, _ in self.app.started], ["1"])

    def test_an_agent_that_ended_by_itself_does_not_come_back(self):
        a = self.add("claude", "master")
        self.app.workloads = [SimpleNamespace(record=a, state=State.EXITED)]
        autostart.restore(self.app, pause=0, say=lambda _: None)
        self.assertEqual(self.app.started, [])
        self.assertEqual(autostart.load(self.app.c), {})

    def test_missing_repository_is_dropped_failure_is_kept(self):
        self.add("claude", "gone", self.repo.parent/"usuniete")
        bad = self.add("claude", "bad")
        said = []
        started, failed = autostart.restore(self.app, pause=0, say=said.append)
        self.app.fail = {"bad"}
        self.app.started.clear()
        started, failed = autostart.restore(self.app, pause=0, say=said.append)
        self.assertEqual(failed, [bad.key])
        self.assertEqual(set(autostart.load(self.app.c)), {bad.key})      # tried again at the next restart
        self.assertTrue(any("katalogu już nie ma" in s for s in said))

    def test_foreign_entries_are_never_acted_on(self):
        self.app.c.prepare()
        autostart.path(self.app.c).write_text('{"0123456789abcdef0123": {"kind": "terminal", "repo": "%s", "instance": "x"}}' % self.repo)
        autostart.restore(self.app, pause=0, say=lambda _: None)
        self.assertEqual(self.app.started, [])

    def test_waits_for_the_runtime_at_boot_then_gives_up(self):
        self.add("claude", "master")
        self.app.down = 2
        started, _ = autostart.restore(self.app, pause=0, sleep=lambda _: None, say=lambda _: None)
        self.assertEqual(len(started), 1)
        self.app.down = 10**6
        with self.assertRaises(HubiError):
            autostart.restore(self.app, wait=0, pause=0, sleep=lambda _: None, say=lambda _: None)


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

    def test_unit_starts_after_the_runtime_with_the_owners_path_only_at_boot(self):
        autostart.switch(self.app, True, run=self.fake_run, path=str(self.bin))
        text = autostart.unit_path(self.app.c).read_text()
        for line in ("After=hubi6-tmux.service", "Wants=hubi6-tmux.service",
                     f"ExecStart=/bin/bash -lc 'exec {self.bin}/hubi6 restore now'", "WantedBy=default.target", "Type=oneshot"):
            self.assertIn(line, text)
        self.assertIn(["systemctl", "--user", "enable", "hubi6-restore.service"], self.calls)
        self.assertFalse(any("--now" in c for c in self.calls))           # enabling never starts sessions now
        self.assertTrue(autostart.enabled(self.app.c))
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
        with self.assertRaisesRegex(HubiError, "Program unavailable: codex"):
            autostart.switch(self.app, True, run=self.fake_run, path=str(self.bin))
        self.assertFalse(autostart.enabled(self.app.c))


if __name__ == "__main__":
    unittest.main()
