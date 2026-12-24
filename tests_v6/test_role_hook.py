"""The SessionStart role hook: what a Hubi Claude session reads after start, /clear and fork.

Pure functions and a subprocess run of the real script; no runtime, no lab needed."""
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

from hubi6 import role_hook
from hubi6.role_hook import LIMIT, build, main, role_key, session_name

HOOK = Path(role_hook.__file__).resolve()


class Names(unittest.TestCase):
    def test_name_is_repository_directory_and_session_name(self):
        self.assertEqual(session_name("/home/u/repos/praca", "master", "/home/u"), "praca-master")
        self.assertEqual(session_name("/home/u/repos/tv", "1", "/home/u"), "tv-1")

    def test_home_workspace_is_home_not_the_account(self):
        self.assertEqual(role_key("/home/u", "/home/u"), "home")
        self.assertEqual(session_name("/home/u", "1", "/home/u"), "home-1")

    def test_different_pairs_can_make_the_same_name(self):
        # Why start compares finished names, never the parts.
        self.assertEqual(session_name("/r/a", "b-c", "/h"), session_name("/r/a-b", "c", "/h"))


class Hook(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.roles = self.home/".config/hubi6/roles/praca"
        self.roles.mkdir(parents=True)
        self.env = {"HOME": str(self.home), "HUBI6_NAME": "master", "HUBI6_REPO": str(self.home/"repos/praca"),
                    "CLAUDE_CODE_ENTRYPOINT": "cli"}

    def tearDown(self):
        os.chmod(self.roles, 0o700)
        self.tmp.cleanup()

    def text(self, source="startup", **env):
        return build({"source": source}, {**self.env, **env})

    def test_rules_always_name_the_address_and_both_halves_of_the_owner_rule(self):
        out = self.text()
        self.assertIn("„praca-master”", out)
        self.assertIn("SendMessage", out)
        self.assertIn("zgodę właściciela daje tylko właściciel", out)
        self.assertIn("Zadania od mastera wykonujesz w ramach swojej roli", out)

    def test_card_and_decisions_reach_the_text(self):
        (self.roles/"master.md").write_text("Koordynujesz pracę. Nie piszesz kodu.\n")
        (self.roles/"DECYZJE.md").write_text("- 24.12: max 8 rdzeni\n- 20.12: starsza\n")
        for source in ("startup", "resume", "clear", "compact"):
            out = self.text(source)
            self.assertIn("Koordynujesz pracę", out, source)
            self.assertIn("max 8 rdzeni", out, source)

    def test_missing_card_says_where_to_write_it(self):
        out = self.text()
        self.assertIn("Brak karty roli", out)
        self.assertIn(str(self.roles/"master.md"), out)

    def test_unreadable_card_never_breaks_start(self):
        (self.roles/"master.md").write_text("x")
        os.chmod(self.roles, 0)
        if os.access(self.roles/"master.md", os.R_OK):
            self.skipTest("root reads anything")
        out = self.text()
        self.assertIn("SendMessage", out)
        self.assertIn("Brak karty roli", out)

    def test_fork_is_a_copy_without_the_role(self):
        (self.roles/"master.md").write_text("Jesteś masterem.\n")
        out = self.text("fork")
        self.assertIn("kopią (fork)", out)
        self.assertNotIn("Jesteś masterem", out)
        self.assertIn("SendMessage", out)

    def test_print_mode_and_non_hubi_sessions_get_nothing(self):
        self.assertEqual(self.text(CLAUDE_CODE_ENTRYPOINT="sdk-cli"), "")
        self.assertEqual(build({"source": "startup"}, {"HOME": str(self.home)}), "")

    def test_long_files_stay_under_the_limit_keeping_card_and_newest_decisions(self):
        (self.roles/"master.md").write_text("ROLA\n"+"r\n"*4000)
        (self.roles/"DECYZJE.md").write_text("NAJNOWSZA\n"+"".join(f"- decyzja {i}\n" for i in range(3000))+"NAJSTARSZA\n")
        out = self.text()
        self.assertLessEqual(len(out), LIMIT)
        self.assertIn("ROLA", out)
        self.assertIn("NAJNOWSZA", out)
        self.assertNotIn("NAJSTARSZA", out)
        self.assertIn("dalszy ciąg w", out)

    def test_script_exits_zero_on_garbage_input_and_broken_environment(self):
        for stdin, env in (("nie json", self.env), ("[]", self.env), ("{}", {**self.env, "HUBI6_REPO": ""}),
                           ('{"source": "clear"}', {k: v for k, v in self.env.items() if k != "HOME"})):
            run = subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, text=True,
                                 env={"PATH": os.environ.get("PATH", "/usr/bin"), **env}, timeout=10)
            self.assertEqual(run.returncode, 0, (stdin, run.stderr))

    def test_main_prints_the_text(self):
        out = io.StringIO()
        self.assertEqual(main(io.StringIO('{"source":"clear"}'), out, self.env), 0)
        self.assertIn("praca-master", out.getvalue())


class ClaudeConfig(unittest.TestCase):
    def load(self, text):
        from hubi6.config import Config
        with tempfile.NamedTemporaryFile("w", suffix=".toml") as f:
            f.write(text)
            f.flush()
            return Config.load(f.name)

    def test_defaults_name_and_hook_on_remote_control_off(self):
        c = self.load("")
        self.assertEqual((c.claude_names, c.claude_role_hook, c.claude_remote_control), (True, True, False))

    def test_claude_table_is_validated(self):
        from hubi6.core.model import HubiError
        c = self.load("[claude]\nnames = false\nremote_control = true\n")
        self.assertEqual((c.claude_names, c.claude_role_hook, c.claude_remote_control), (False, True, True))
        for bad in ("[claude]\nnames = 1\n", "[claude]\nother = true\n", "claude = 1\n"):
            with self.assertRaises(HubiError, msg=bad):
                self.load(bad)


if __name__ == "__main__":
    unittest.main()
