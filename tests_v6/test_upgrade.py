"""`make upgrade`: which sessions keep it from starting, and the whole upgrade under the lab UID."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest import mock

from tests_v6.support import LAB, bootstrap, repo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT/"tools"))
import upgrade_v6 as up  # noqa: E402


def session(kind, instance="primary", scope="s"):
    return N(record=N(id=kind+instance, key=kind+instance, kind=kind, repo=N(path="/r/dom"), instance=instance, scope=scope),
             session=N(pid=10))


class Working(unittest.TestCase):
    def why(self, w, *, status="idle", others=(), turn=None, own=""):
        app = N(c=None, claude_statuses=lambda ws: {x.record.id: status for x in ws if status}, codex_file=lambda _: "file")
        processes = {10: (1, ["agent"]), **{20+i: (10, argv) for i, argv in enumerate(others)}}
        with mock.patch("hubi6.codex_reply.requests", return_value=[]), \
                mock.patch("hubi6.codex_resume.last_turn_event", return_value=turn):
            return [why for _, why in up.working(app, [w], lambda _: processes, own)]

    def test_claude_is_free_only_when_idle_with_nothing_in_the_background(self):
        claude = session("claude")
        self.assertEqual(self.why(claude), [])
        self.assertEqual(self.why(claude, others=[["node", "/x/mcp-server"]]), [])
        self.assertEqual(self.why(claude, status="busy"), ["pracuje"])
        self.assertEqual(self.why(claude, status="waiting"), ["czeka na Twój wybór"])
        self.assertEqual(self.why(claude, status=None), ["nie podaje, co robi"])
        shell = ["/bin/bash", "-c", "source /home/x/.claude/shell-snapshots/snapshot-bash-a.sh && make"]
        self.assertEqual(self.why(claude, others=[shell]), ["ma polecenie uruchomione w tle"])

    def test_codex_is_busy_during_a_turn_and_a_terminal_while_a_program_runs(self):
        self.assertEqual(self.why(session("codex"), turn={"type": "task_started"}), ["pracuje"])
        self.assertEqual(self.why(session("codex"), turn={"type": "task_complete"}), [])
        self.assertEqual(self.why(session("terminal")), [])
        self.assertEqual(self.why(session("terminal"), others=[["/usr/bin/vim", "x"]]), ["ma uruchomiony program (vim)"])

    def test_the_session_the_command_was_typed_in_does_not_block_itself(self):
        self.assertEqual(self.why(session("claude", scope="mine"), status="busy", own="mine"), [])
        self.assertEqual(self.why(session("claude", scope="other"), status="busy", own="mine"), ["pracuje"])


@unittest.skipUnless(LAB, "the upgrade replaces the installation; it requires the disposable UID")
class Upgrade(unittest.TestCase):
    def test_sessions_come_back_on_the_new_version_and_a_broken_one_is_undone(self):
        app = bootstrap()
        for w in app.runtime_snapshot().workloads:
            app.stop(w.record.id)
        path = repo("upgrade")
        home = Path.home()
        source = Path(tempfile.mkdtemp(dir=home))
        shutil.copytree(ROOT, source/"src", ignore=shutil.ignore_patterns("__pycache__", ".git", "dist"))
        source = source/"src"
        env = dict(os.environ, PYTHONPATH="")

        def sh(*argv):
            return subprocess.run([str(a) for a in argv], cwd=source, env=env, capture_output=True, text=True, timeout=400)

        def commit(name, text):
            with open(source/name, "a") as f:
                f.write(text)
            sh("git", "add", "-A")
            done = sh("git", "-c", "user.name=lab", "-c", "user.email=lab@example.invalid", "commit", "-qm", "x")
            self.assertEqual(done.returncode, 0, done.stderr)
            return sh("git", "rev-parse", "HEAD").stdout.strip()

        def installed():
            return up.revision(home/".local/lib/hubi6")

        def running():
            return {w.record.kind: w.record.id for w in app.runtime_snapshot().workloads
                    if w.record.repo.path == str(path) and w.state.name == "RUNNING"}

        def upgrade(*words):
            return sh(sys.executable, "-B", "tools/upgrade_v6.py", *words)

        def cleanup():
            for w in app.runtime_snapshot().workloads:
                if w.record.repo.path == str(path):
                    app.stop(w.record.id)
            sh(sys.executable, home/".local/lib/hubi6/install.py", "uninstall")
            shutil.rmtree(source.parent, ignore_errors=True)
            bootstrap()
        self.addCleanup(cleanup)
        sh("git", "init", "-q")
        first = commit("hubi6/__init__.py", "\n# one\n")
        self.assertEqual(sh(sys.executable, "tools/build_v6.py").returncode, 0)
        done = sh(sys.executable, "dist/hubi6/install.py", "install")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(installed(), first)
        done = upgrade()
        self.assertEqual((done.returncode, "Masz już tę wersję" in done.stdout), (0, True), done.stdout+done.stderr)

        before = {kind: app.start(kind, str(path), "praca").id for kind in ("claude", "terminal")}
        self.assertEqual(set(running()), set(before))
        second = commit("hubi6/__init__.py", "\n# two\n")
        done = upgrade()                                     # the fake Claude does not say what it does
        self.assertEqual(done.returncode, 3, done.stdout+done.stderr)
        self.assertIn("claude upgrade praca: nie podaje, co robi", done.stdout)
        self.assertEqual((installed(), running()), (first, before))          # nothing was touched

        done = upgrade("--now")
        self.assertEqual(done.returncode, 0, done.stdout+done.stderr)
        self.assertIn(up.DONE, done.stdout)
        self.assertEqual(installed(), second)
        after = running()
        self.assertEqual(set(after), set(before))
        self.assertFalse(set(after.values()) & set(before.values()))

        broken = commit("hubi6/doctor.py", "\nraise RuntimeError('broken on purpose')\n")
        done = upgrade("--now")
        self.assertEqual(done.returncode, 1, done.stdout+done.stderr)
        self.assertIn("wróciła poprzednia wersja", done.stdout)
        self.assertNotEqual(installed(), broken)
        self.assertEqual((installed(), set(running())), (second, set(before)))

        done = upgrade("--now", "--back")
        self.assertEqual(done.returncode, 0, done.stdout+done.stderr)
        self.assertEqual((installed(), set(running())), (first, set(before)))


if __name__ == "__main__":
    unittest.main()
