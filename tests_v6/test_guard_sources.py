"""The guard's own files in this repository (guard/) and guard/install.sh.

Unit tests install into temporary directories only, never into the live guard
directory. The guard's own test suite (guard/tests/run.sh) runs in the lab UID.
"""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock

from hubi6 import guard as G
from tests_v6.support import LAB

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT/"guard"
FILES = ["README.md", "limits.py", "reset_credit.py", "watchdog.sh", "watchdog.v4.sh", "watchdog.v48.sh", "watchdog.v49.sh", "watchdog.v410.sh"]


def install(dest, src=SRC):
    return subprocess.run(["bash", str(src/"install.sh"), str(dest)], capture_output=True, text=True, timeout=30,
                          env={**os.environ, "WD_DIR": ""})


class GuardSourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name)/"codex-watchdog"

    def test_the_repository_has_a_working_guard(self):
        for name in FILES+["install.sh", "tests/run.sh"]:
            self.assertTrue((SRC/name).is_file(), name)
        # Hubi names the running version by the kept file identical to watchdog.sh.
        self.assertEqual((SRC/"watchdog.sh").read_bytes(), (SRC/"watchdog.v410.sh").read_bytes())
        for name in ["install.sh", "watchdog.sh", "watchdog.v4.sh", "watchdog.v48.sh", "watchdog.v49.sh", "watchdog.v410.sh", "tests/run.sh"]:
            self.assertTrue(os.access(SRC/name, os.X_OK), name)
            subprocess.run(["bash", "-n", str(SRC/name)], check=True)
        for name in ["limits.py", "reset_credit.py"]:
            compile((SRC/name).read_text(), name, "exec")

    def test_install_copies_every_file_once(self):
        p = install(self.dest)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("skopiowano 8 z 8", p.stdout)
        self.assertEqual(sorted(f.name for f in self.dest.iterdir()), sorted(FILES))   # no temp file left behind
        for name in FILES:
            self.assertEqual((self.dest/name).read_bytes(), (SRC/name).read_bytes(), name)
        self.assertTrue(os.access(self.dest/"watchdog.sh", os.X_OK))
        p = install(self.dest)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("skopiowano 0 z 8", p.stdout)
        self.assertEqual(G.version_label(self.dest/"watchdog.v49.sh"), "v4.9")
        self.assertEqual(G.version_label(self.dest/"watchdog.v410.sh"), "v4.10")

    def test_install_never_overwrites_another_file(self):
        self.dest.mkdir()
        (self.dest/"limits.py").write_text("# the owner's own edit\n")
        (self.dest/"state.codex-praca").write_text("CP=CP20\nSTATE=PAUSED_5H\n")
        p = install(self.dest)
        self.assertEqual(p.returncode, 1)
        self.assertIn("inny plik już jest", p.stderr)
        self.assertIn("nic nie skopiowano", p.stderr)
        self.assertEqual(sorted(f.name for f in self.dest.iterdir()), ["limits.py", "state.codex-praca"])
        self.assertEqual((self.dest/"limits.py").read_text(), "# the owner's own edit\n")

    def test_a_guard_switched_to_another_kept_version_is_not_a_conflict(self):
        install(self.dest)
        (self.dest/"watchdog.sh").write_bytes((SRC/"watchdog.v48.sh").read_bytes())   # hubi guard version v4.8
        p = install(self.dest)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((self.dest/"watchdog.sh").read_bytes(), (SRC/"watchdog.v48.sh").read_bytes())

    def test_an_own_readme_stays(self):
        self.dest.mkdir()
        (self.dest/"README.md").write_text("notatki właściciela\n")
        p = install(self.dest)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("skopiowano 7 z 8", p.stdout)
        self.assertIn("zostawiono: README.md (własny)", p.stdout)
        self.assertEqual((self.dest/"README.md").read_text(), "notatki właściciela\n")

    def test_a_version_kept_only_in_the_guard_directory_is_not_a_conflict(self):
        # Review #18 B: hubi guard version switches to any watchdog.v*.sh of the directory.
        self.dest.mkdir()
        (self.dest/"watchdog.v47.sh").write_text("#!/usr/bin/env bash\n# v4.7\n")
        shutil.copy2(self.dest/"watchdog.v47.sh", self.dest/"watchdog.sh")
        p = install(self.dest)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("zostawiono: watchdog.sh (= watchdog.v47.sh)", p.stdout)
        self.assertEqual((self.dest/"watchdog.sh").read_text(), "#!/usr/bin/env bash\n# v4.7\n")

    def test_a_failed_copy_is_an_error_and_leaves_no_temp_file(self):
        # Review #18 A: a cp error once counted as copied and left .install-* behind.
        if os.geteuid() == 0:
            self.skipTest("root reads any file")
        src = self.dest.parent/"src"
        shutil.copytree(SRC, src)
        (src/"limits.py").chmod(0)
        p = install(self.dest, src)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("przerwane przy limits.py", p.stderr)
        self.assertFalse((self.dest/"limits.py").exists())
        self.assertEqual([f.name for f in self.dest.iterdir() if f.name.startswith(".install")], [])
        (src/"limits.py").chmod(0o644)
        p = install(self.dest, src)                      # the next run finishes the job
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(sorted(f.name for f in self.dest.iterdir()), sorted(FILES))


@unittest.skipUnless(LAB, "the guard's own tests use tmux; they run only in the lab UID")
class GuardOwnTests(unittest.TestCase):
    @unittest.skipIf(os.environ.get("HUBI6_GUARD_TESTS") == "separate", "tools/test_v6.py runs it beside this suite")
    def test_guard_test_suite_passes(self):
        p = subprocess.run(["bash", str(SRC/"tests/run.sh")], capture_output=True, text=True, timeout=1200)
        tail = "\n".join(p.stdout.splitlines()[-15:])
        self.assertEqual(p.returncode, 0, [line for line in p.stdout.splitlines() if line.startswith("FAIL")] or tail)
        self.assertIn("FAIL=0", p.stdout)


if __name__ == "__main__":
    unittest.main()


class LimitsBrokenPipe(unittest.TestCase):
    """limits.py: an app-server that is gone before the first request (EPIPE) is init-eof, not a traceback."""

    def load(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("guard_limits", SRC/"limits.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def fake(self, fail_at):
        class Pipe:
            writes = 0
            def write(self, data):
                Pipe.writes += 1
                if Pipe.writes >= fail_at:
                    raise BrokenPipeError(32, "Broken pipe")
            def flush(self):
                pass
            def close(self):
                pass
        r, w = os.pipe()
        os.write(w, b'{"jsonrpc":"2.0","id":1,"result":{}}\n')
        os.close(w)
        out = os.fdopen(r, "rb")
        return lambda *a, **k: type("P", (), {"stdin": Pipe(), "stdout": out, "pid": 2**22+12345,
                                              "wait": lambda self, timeout=None: 0})()

    def test_epipe_on_the_first_or_a_later_request(self):
        limits = self.load()
        for fail_at, reason in ((1, "init-eof"), (2, "read-eof")):
            with unittest.mock.patch.object(limits.subprocess, "Popen", self.fake(fail_at)), \
                 unittest.mock.patch.object(limits.os, "killpg", lambda *a: None):
                self.assertEqual(limits.probe(), f"status=error reason={reason}")
