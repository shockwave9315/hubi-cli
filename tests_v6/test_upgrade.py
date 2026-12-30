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
    def why(self, w, *, status="idle", others=(), turn=None, own="", file="file"):
        app = N(c=N(home=Path("/nowhere")), store=N(conversation=lambda _: "rozmowa"), claude_statuses=lambda ws: {x.record.id: status for x in ws if status}, codex_file=lambda _: file)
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
        self.assertEqual(self.why(session("codex")), ["pracuje"])       # a turn longer than the part Hubi reads
        self.assertEqual(self.why(session("codex"), file=None), ["nie wiadomo, co robi"])
        self.assertEqual(self.why(session("codex"), file=None, others=[["npm", "test"]]), ["ma coś uruchomionego w tle"])
        self.assertEqual(self.why(session("terminal")), [])
        self.assertEqual(self.why(session("terminal"), others=[["/usr/bin/vim", "x"]]), ["ma uruchomiony program (vim)"])

    def test_the_session_the_command_was_typed_in_does_not_block_itself(self):
        self.assertEqual(self.why(session("claude", scope="mine"), status="busy", own="mine"), [])
        self.assertEqual(self.why(session("claude", scope="other"), status="busy", own="mine"), ["pracuje"])


class ComeBack(unittest.TestCase):
    """From the first stop on every session is started again, whatever fails."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.c = N(home=self.home)
        for place, name in ((self.home/".local/lib/hubi6", "old"), (self.home/"work/next", "new")):
            place.mkdir(parents=True)
            (place/"REVISION").write_text(name)
        self.up, self.calls, self.said = {"a", "b", "c"}, [], []
        self.fail = {}

    def fake_run(self, *argv, **_):
        words = [str(a) for a in argv]
        self.calls.append(words)
        if words[1:2] == ["list"]:
            if "list" in self.fail:
                return N(returncode=1, stdout="śmieci", stderr="")
            return N(returncode=0, stderr="", stdout=json.dumps({"workloads": [
                {"type": "claude", "repo": "/r/dom", "instance": i, "state": "RUNNING"} for i in self.up]}))
        if words[1] == "doctor":                       # for people without --json
            return N(returncode=0, stdout='{"runtime_ready": true}' if "--json" in words else "PASS", stderr="")
        what = "install" if "install" in words else words[1]
        which = words[2].removeprefix("claude") if what == "stop" else words[words.index("--instance")+1] if what == "start" else Path(words[2]).parent.name
        problem = self.fail.get((what, which))
        if problem:
            raise problem
        if what == "install":
            (self.home/".local/lib/hubi6/REVISION").write_text((Path(words[2]).parent/"REVISION").read_text())
        (self.up.discard if what == "stop" else self.up.add if what == "start" else str)(which)
        return N(returncode=0, stdout="", stderr="")

    def replace(self, want=None):
        found = [session("claude", i) for i in "abc"]
        with mock.patch.object(up, "run", self.fake_run), mock.patch.object(up, "present", return_value=(found, [])), \
                mock.patch.object(up, "pause_timers", return_value=[]), mock.patch.object(up, "refusal", return_value=""), \
                mock.patch.object(up, "say", self.said.append), mock.patch.object(up.time, "sleep"), \
                mock.patch("hubi6.config.Config.load", return_value=self.c), mock.patch("hubi6.services.App"), \
                mock.patch("hubi6.autostart.load", return_value={}), mock.patch("hubi6.autostart.prune"), mock.patch("hubi6.autostart.report_asking"), \
                mock.patch("hubi6.autostart.want", side_effect=want):
            return up.replace(self.home/"work", "", now=True)

    def test_everything_works(self):
        self.assertEqual(self.replace(), 0, self.said)
        self.assertEqual((self.up, up.revision(self.home/".local/lib/hubi6")), ({"a", "b", "c"}, "new"))
        self.assertEqual(up.revision(self.home/"work/previous"), "old")

    def test_all_come_back_after_each_failure(self):
        timeout = subprocess.TimeoutExpired("hubi", 1)
        def busy(app, record):
            if record.instance == "b":
                raise RuntimeError("lock")
        cases = {"list not saved": ({}, busy), "stop hangs": ({("stop", "b"): timeout}, None),
                 "installer hangs": ({("install", "next"): timeout}, None), "no installer": ({("install", "next"): OSError()}, None)}
        for name, (fail, want) in cases.items():
            with self.subTest(name):
                self.up, self.fail, self.said = {"a", "b", "c"}, fail, []
                self.assertEqual(self.replace(want), 1)
                self.assertEqual((self.up, up.revision(self.home/".local/lib/hubi6")), ({"a", "b", "c"}, "old"), self.said)
                self.assertFalse((self.home/"work/previous").exists())

    def test_one_start_that_hangs_leaves_the_others_running_and_is_named(self):
        self.fail = {("start", "a"): subprocess.TimeoutExpired("hubi", 1)}
        self.assertEqual(self.replace(), 1)
        self.assertEqual(self.up, {"b", "c"})
        self.assertIn("nie działają: claude dom a", self.said[-1])

    def test_a_codex_without_a_conversation_starts_new_instead_of_a_list(self):
        def app(now, saved):
            return N(codex_conversation=lambda _: now, store=N(conversation=lambda _: saved))
        self.assertEqual([up.resumes(app(*a), session("codex")) for a in ((None, None), ("x", None), (None, "x"))], [False, True, True])
        self.assertTrue(up.resumes(app(None, None), session("claude")))
        self.assertFalse(up.resumes(app("x", "x"), session("terminal")))
        up_before, self.up = self.up, set()
        with mock.patch.object(up, "run", self.fake_run), mock.patch.object(up, "say"), mock.patch.object(up.time, "sleep"):
            up.start("hubi6", [{"kind": "codex", "repo": "/r/dom", "instance": i, "resume": i == "a"} for i in "ab"])
        self.assertEqual(["--resume" in c for c in self.calls if c[1] == "start"], [True, False])
        self.up = up_before

    def test_the_unit_gets_names_of_the_callers_variables_never_their_values(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "tajne", "PATH": "/bin", "INNE": "x"}, clear=True), \
                mock.patch("hubi6.services.launcher_umask", return_value=0o77):
            self.assertEqual(up.inherited(), ["--property=UMask=0077", "--setenv=ANTHROPIC_API_KEY"])

    def test_an_unreadable_list_starts_everything_and_blames_no_session(self):
        self.fail = {"list": True}
        self.assertEqual(self.replace(), 1)
        self.assertEqual(self.up, {"a", "b", "c"})
        self.assertIn("nie da się sprawdzić", self.said[-1])

    def test_an_error_while_pausing_brings_the_timers_back(self):
        calls = []
        def run(*argv, **_):
            calls.append(argv[2:])
            if argv[2] == "stop" and "update" in argv[3]:
                raise subprocess.TimeoutExpired("systemctl", 1)
            return N(returncode=0, stdout="active", stderr="")
        with mock.patch.object(up, "run", run), self.assertRaises(subprocess.TimeoutExpired):
            up.pause_timers()
        self.assertEqual([c for c in calls if c[0] == "start"], [("start", t+".timer") for t in up.TIMERS])

    def test_an_interrupted_codex_update_or_an_unclear_session_refuses_before_any_stop(self):
        from hubi6.core.model import State
        with mock.patch("hubi6.codex_update.read_state", return_value={"installing": {"to": "1"}}):
            self.assertIn("aktualizacja Codexa", up.refusal(self.c, []))
        w = session("claude", "x")
        with mock.patch("hubi6.codex_update.read_state", return_value={}):
            self.assertIn("claude dom x", up.refusal(self.c, [N(**vars(w), state=State.UNKNOWN)]))
            self.assertEqual(up.refusal(self.c, [N(**vars(w), state=State.EXITED)]), "")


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

        def update(**options):                              # `hubi update`, with this repository in GitHub's place
            code = ("import sys; from hubi6 import update; from hubi6.config import Config; "
                    f"sys.exit(update.run(Config.load(), url={str(source)!r}, **{options!r}))")
            return sh(sys.executable, "-B", "-c", code)

        def cleanup():
            for w in app.runtime_snapshot().workloads:
                if w.record.repo.path == str(path):
                    app.stop(w.record.id)
            sh(sys.executable, home/".local/lib/hubi6/install.py", "uninstall")
            shutil.rmtree(source.parent, ignore_errors=True)
            bootstrap()
        self.addCleanup(cleanup)
        sh("git", "init", "-q", "-b", "main")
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

        done = update()                                      # the same refusal, with its own advice
        self.assertEqual(done.returncode, 3, done.stdout+done.stderr)
        self.assertIn("hubi update --now", done.stdout)
        self.assertEqual((installed(), running()), (first, before))

        done = update(now=True)
        self.assertEqual(done.returncode, 0, done.stdout+done.stderr)
        self.assertIn(up.DONE, done.stdout)
        self.assertEqual(installed(), second)
        after = running()
        self.assertEqual(set(after), set(before))
        self.assertFalse(set(after.values()) & set(before.values()))

        kept = running()
        commit("hubi6/doctor.py", "\nraise RuntimeError('broken on purpose')\n")
        done = upgrade("--now")                              # seen before any stop
        self.assertEqual(done.returncode, 1, done.stdout+done.stderr)
        self.assertIn("Nic nie zatrzymano", done.stderr)
        self.assertEqual((installed(), running()), (second, kept))

        sh("git", "checkout", "-q", "HEAD~1", "--", "hubi6/doctor.py")  # and one that breaks only where it is installed
        broken = commit("hubi6/doctor.py", "\nif '/.local/lib/' in __file__:\n    raise RuntimeError('broken on purpose')\n")
        done = upgrade("--now")
        self.assertEqual(done.returncode, 1, done.stdout+done.stderr)
        self.assertIn("wróciła poprzednia wersja", done.stdout)
        self.assertNotEqual(installed(), broken)
        self.assertEqual((installed(), set(running())), (second, set(before)))

        done = update(now=True, back=True)
        self.assertEqual(done.returncode, 0, done.stdout+done.stderr)
        self.assertEqual((installed(), set(running())), (first, set(before)))


if __name__ == "__main__":
    unittest.main()
