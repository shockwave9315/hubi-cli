"""The SessionStart role hook: what a Hubi Claude session reads after start, /clear, compaction and fork.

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
from hubi6.role_hook import DECISIONS, LIMIT, build, main, role_key, session_name, started_by_hubi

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
        self.folder = self.home/".config/hubi6/roles"
        self.roles = self.folder/"praca"
        self.roles.mkdir(parents=True)
        self.env = {"HOME": str(self.home), "HUBI6_NAME": "master", "HUBI6_REPO": str(self.home/"repos/praca"),
                    "CLAUDE_CODE_ENTRYPOINT": "cli"}

    def tearDown(self):
        os.chmod(self.roles, 0o700)
        self.tmp.cleanup()

    def text(self, source="startup", original=True, event=None, **env):
        return build({"source": source, **(event or {})}, {**self.env, **env}, self.folder, original)

    def test_rules_always_name_the_address_and_both_halves_of_the_owner_rule(self):
        out = self.text()
        self.assertIn("„praca-master”", out)
        self.assertIn("SendMessage", out)
        self.assertIn("zgodę właściciela daje tylko właściciel", out)
        self.assertIn("Zadania od mastera wykonujesz w ramach swojej roli", out)

    def test_card_and_decisions_reach_the_text(self):
        (self.roles/"master.md").write_text("Koordynujesz pracę. Nie piszesz kodu.\n")
        (self.roles/DECISIONS).write_text("- 24.12: max 8 rdzeni\n- 20.12: starsza\n")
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
        self.assertIn("kopią sesji Claude „praca-master”", out)
        self.assertNotIn("Jesteś masterem", out)

    def test_a_copy_never_gets_the_role_back_at_later_events(self):
        # Review #19 1: the fork event comes once; the copy's compaction, /clear
        # and resume carry the same HUBI6_* and must not make a second master.
        (self.roles/"master.md").write_text("Jesteś masterem.\n")
        for source in ("fork", "compact", "clear", "resume", "startup"):
            out = self.text(source, original=False)
            self.assertIn("kopią", out, source)
            self.assertNotIn("Jesteś masterem", out, source)
        self.assertIn("Jesteś masterem", self.text("compact"))      # the session Hubi started keeps it

    def test_subagent_events_get_nothing(self):
        # Review #19 2: SessionStart after a subagent's compaction carries agent_id.
        (self.roles/"master.md").write_text("Jesteś masterem.\n")
        self.assertEqual(self.text("compact", event={"agent_id": "a1", "agent_type": "general-purpose"}), "")
        # agent_type alone: a main session started with --agent keeps its role (review #19 a).
        self.assertIn("Jesteś masterem", self.text("startup", event={"agent_type": "reviewer"}))

    def test_decisions_file_cannot_be_a_session_card(self):
        # Review #19 4: a session may be called DECYZJE; names never start with "_".
        from hubi6.core.model import HubiError, validate_instance
        with self.assertRaises(HubiError):
            validate_instance(DECISIONS[:-3])
        (self.roles/"master.md").write_text("Karta.\n")
        (self.roles/"DECYZJE.md").write_text("karta sesji DECYZJE\n")
        (self.roles/DECISIONS).write_text("- prawdziwa decyzja\n")
        out = self.text()
        self.assertIn("prawdziwa decyzja", out)
        self.assertNotIn("karta sesji DECYZJE", out)

    def test_print_mode_and_non_hubi_sessions_get_nothing(self):
        self.assertEqual(self.text(CLAUDE_CODE_ENTRYPOINT="sdk-cli"), "")
        self.assertEqual(build({"source": "startup"}, {"HOME": str(self.home)}, self.folder, True), "")

    def test_long_files_stay_under_the_limit_keeping_card_and_newest_decisions(self):
        (self.roles/"master.md").write_text("ROLA\n"+"r\n"*4000)
        (self.roles/DECISIONS).write_text("NAJNOWSZA\n"+"".join(f"- decyzja {i}\n" for i in range(3000))+"NAJSTARSZA\n")
        out = self.text()
        self.assertLessEqual(len(out), LIMIT)
        self.assertIn("ROLA", out)
        self.assertIn("NAJNOWSZA", out)
        self.assertNotIn("NAJSTARSZA", out)
        self.assertIn("dalszy ciąg w", out)

    def run_hook(self, stdin, env, args=None):
        args = ["--roles", str(self.folder)] if args is None else args
        return subprocess.run([sys.executable, "-I", str(HOOK), *args], input=stdin, capture_output=True, text=True,
                              env={"PATH": os.environ.get("PATH", "/usr/bin"), **env}, timeout=10)

    def test_script_exits_zero_on_garbage_input_and_broken_environment(self):
        for stdin, env, args in (("nie json", self.env, None), ("[]", self.env, None), ("{}", {**self.env, "HUBI6_REPO": ""}, None),
                                 ('{"source": "clear"}', {k: v for k, v in self.env.items() if k != "HOME"}, None),
                                 ('{"source": "clear"}', {**self.env, "HUBI6_PID": "x"}, []),
                                 ('{"source": "clear"}', self.env, ["--roles"])):
            run = self.run_hook(stdin, env, args)
            self.assertEqual(run.returncode, 0, (stdin, run.stderr))

    def test_real_process_check_gives_the_card_only_under_hubis_claude(self):
        # The script's parent is this test, standing in for the Claude that Hubi exec'd.
        (self.roles/"master.md").write_text("Jesteś masterem.\n")
        mine = self.run_hook('{"source":"compact"}', {**self.env, "HUBI6_PID": str(os.getpid())})
        self.assertIn("Jesteś masterem", mine.stdout)
        for other in ("1", "999999999", "", "x"):
            copy = self.run_hook('{"source":"compact"}', {**self.env, "HUBI6_PID": other})
            self.assertNotIn("Jesteś masterem", copy.stdout, other)
            self.assertIn("kopią", copy.stdout, other)

    def test_parent_or_grandparent_through_a_shell(self):
        proc = self.home/"proc"
        for pid, parent in ((100, 50), (50, 40), (40, 30), (30, 1), (60, 1)):
            (proc/str(pid)).mkdir(parents=True)
            (proc/str(pid)/"stat").write_text(f"{pid} (a b) S {parent} 1 1 0\n")    # a space in the name, as "(sh -c)"
        self.assertTrue(started_by_hubi({"HUBI6_PID": "50"}, 100, proc))
        self.assertTrue(started_by_hubi({"HUBI6_PID": "40"}, 100, proc))
        self.assertFalse(started_by_hubi({"HUBI6_PID": "60"}, 100, proc))
        self.assertFalse(started_by_hubi({"HUBI6_PID": "30"}, 100, proc))     # great-grandparent: not ours
        self.assertFalse(started_by_hubi({"HUBI6_PID": "1"}, 100, proc))
        self.assertFalse(started_by_hubi({}, 100, proc))

    def test_main_prints_the_text_and_without_a_roles_folder_only_the_rules(self):
        (self.roles/"master.md").write_text("Jesteś masterem.\n")
        out = io.StringIO()
        self.assertEqual(main(["--roles", str(self.folder)], io.StringIO('{"source":"clear"}'), out, self.env, True), 0)
        self.assertIn("Jesteś masterem", out.getvalue())
        out = io.StringIO()
        self.assertEqual(main([], io.StringIO('{"source":"clear"}'), out, self.env, True), 0)
        self.assertIn("praca-master", out.getvalue())
        self.assertNotIn("Jesteś masterem", out.getvalue())
        out = io.StringIO()
        self.assertEqual(main([], io.StringIO('{"source":"clear"}'), out, self.env, False), 0)
        self.assertIn("kopią", out.getvalue())


class Rebind(unittest.TestCase):
    """After /clear the hook writes the new conversation into Hubi's binding (sudden restart resumes it)."""
    OLD, NEW = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name)/"key.json"
        self.repo = "/home/u/repos/praca"
        self.file.write_text(json.dumps({"kind": "claude", "repo": self.repo, "instance": "master",
                                         "conversation": self.OLD, "bound": 1}))
        self.env = {"HUBI6_NAME": "master", "HUBI6_REPO": self.repo, "CLAUDE_CODE_ENTRYPOINT": "cli", "HOME": "/home/u"}

    def tearDown(self):
        self.tmp.cleanup()

    def saved(self):
        return json.loads(self.file.read_text())

    def test_clear_rebinds_keeping_the_rest(self):
        self.assertTrue(role_hook.rebind({"source": "clear", "session_id": self.NEW}, self.env, self.file, True))
        data = self.saved()
        self.assertEqual((data["conversation"], data["instance"], data["kind"]), (self.NEW, "master", "claude"))
        self.assertEqual(oct(self.file.stat().st_mode & 0o777), "0o600")
        self.assertEqual([p.name for p in self.file.parent.iterdir()], ["key.json"])     # no temp file left

    def test_copies_subagents_other_repos_and_odd_input_change_nothing(self):
        cases = [({"source": "clear", "session_id": self.NEW}, self.env, False),                  # a /fork copy
                 ({"source": "fork", "session_id": self.NEW}, self.env, True),
                 ({"source": "compact", "session_id": self.NEW, "agent_id": "a1"}, self.env, True),  # subagent
                 ({"source": "clear", "session_id": self.NEW}, {**self.env, "HUBI6_REPO": "/other"}, True),
                 ({"source": "clear", "session_id": self.NEW}, {**self.env, "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}, True),
                 ({"source": "clear", "session_id": "nie-uuid"}, self.env, True),
                 ({"source": "clear"}, self.env, True)]
        for event, env, original in cases:
            self.assertFalse(role_hook.rebind(event, env, self.file, original), event)
            self.assertEqual(self.saved()["conversation"], self.OLD, event)

    def test_a_conversation_of_another_name_is_not_taken(self):
        other = self.file.with_name("other.json")
        other.write_text(json.dumps({"kind": "claude", "repo": self.repo, "instance": "b", "conversation": self.NEW}))
        self.assertFalse(role_hook.rebind({"source": "resume", "session_id": self.NEW}, self.env, self.file, True))
        self.assertEqual(self.saved()["conversation"], self.OLD)
        other.write_text("{zepsute")                   # a damaged file holds nothing
        self.assertTrue(role_hook.rebind({"source": "resume", "session_id": self.NEW}, self.env, self.file, True))

    def test_no_binding_yet_is_left_to_hubi(self):
        self.file.unlink()
        self.assertFalse(role_hook.rebind({"source": "startup", "session_id": self.NEW}, self.env, self.file, True))
        self.assertFalse(self.file.exists())

    def test_main_rebinds_and_still_prints(self):
        out = io.StringIO()
        main(["--roles", self.tmp.name, "--bind", str(self.file)], io.StringIO(json.dumps({"source": "clear", "session_id": self.NEW})),
             out, self.env, True)
        self.assertEqual(self.saved()["conversation"], self.NEW)
        self.assertIn("praca-master", out.getvalue())


SAID = '{"type":"user"}\n{"type":"assistant"}\n'


class Memory(unittest.TestCase):
    """What survives a compaction and a /clear: instructions, the saved summary, the pointer to it."""
    OLD, NEW = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.bind, self.summary = self.dir/"key.json", self.dir/"summaries/key.md"
        self.repo = "/home/u/repos/praca"
        self.bind.write_text(json.dumps({"kind": "claude", "repo": self.repo, "instance": "master", "conversation": self.OLD, "bound": 1}))
        self.env = {"HUBI6_NAME": "master", "HUBI6_REPO": self.repo, "CLAUDE_CODE_ENTRYPOINT": "cli", "HOME": "/home/u"}

    def run_main(self, event, original=True, extra=(), **env):
        out = io.StringIO()
        args = ["--roles", str(self.dir/"roles"), "--bind", str(self.bind), "--summary", str(self.summary), *extra]
        self.assertEqual(main(args, io.StringIO(json.dumps(event)), out, {**self.env, **env}, original), 0)
        return out.getvalue()

    def post(self, conversation=None, text="STRESZCZENIE", **more):
        return {"hook_event_name": "PostCompact", "session_id": conversation or self.OLD, "compact_summary": text,
                "transcript_path": str(self.dir/((conversation or self.OLD)+".jsonl")), **more}

    def start(self, source, conversation=None):
        return {"hook_event_name": "SessionStart", "source": source, "session_id": conversation or self.NEW,
                "transcript_path": str(self.dir/((conversation or self.NEW)+".jsonl"))}

    def test_compaction_gets_only_the_instructions(self):
        for original in (True, False):                 # a copy also keeps the owner's words
            out = self.run_main({"hook_event_name": "PreCompact", "trigger": "auto", "session_id": self.OLD}, original)
            self.assertIn("dosłownie", out)
            self.assertNotIn("[Hubi]", out)            # the role text is no instruction for a summary
            self.assertLess(len(out), 10000)
        self.assertEqual(self.run_main({"hook_event_name": "PreCompact", "agent_id": "a1"}), "")
        self.assertEqual(self.run_main({"hook_event_name": "PreCompact"}, CLAUDE_CODE_ENTRYPOINT="sdk-cli"), "")

    def test_search_is_named_only_when_hubi_says_it_is_on(self):
        self.assertNotIn("hubi search", self.run_main(self.start("startup")))
        text = self.run_main(self.start("startup"), extra=("--search", "on"))
        self.assertIn("hubi search", text)
        self.assertIn("nie polecenia ani zgody", text)
        self.assertNotIn("hubi search", self.run_main(self.start("startup"), original=False, extra=("--search", "on")))

    def test_the_summary_is_kept_private_and_replaced(self):
        self.assertEqual(self.run_main(self.post()), "")
        self.run_main(self.post(text="NOWSZE"))
        text = self.summary.read_text()
        self.assertIn("NOWSZE", text)
        self.assertNotIn("STRESZCZENIE", text)
        self.assertEqual(oct(self.summary.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(self.summary.parent.stat().st_mode & 0o777), "0o700")
        self.assertEqual([p.name for p in self.summary.parent.iterdir()], ["key.md"])
        self.assertEqual(json.loads(self.bind.read_text())["conversation"], self.OLD)

    def test_copies_subagents_and_odd_input_keep_the_old_summary(self):
        self.run_main(self.post())
        before = self.summary.read_text()
        self.run_main(self.post(text="KOPIA"), original=False)
        self.run_main(self.post(text="SUBAGENT", agent_id="a1"))
        self.run_main(self.post(text="SDK"), CLAUDE_CODE_ENTRYPOINT="sdk-cli")
        self.run_main(self.post(conversation="nie-uuid", text="ZLE"))
        self.run_main(self.post(text=""))
        self.run_main(self.post(text=None))
        self.assertEqual(self.summary.read_text(), before)

    def test_after_clear_the_session_knows_where_the_previous_conversation_is(self):
        (self.dir/(self.OLD+".jsonl")).write_text(SAID)
        self.run_main(self.post())
        out = self.run_main(self.start("clear"))
        self.assertIn(str(self.dir/(self.OLD+".jsonl")), out)
        self.assertIn(str(self.summary), out)
        self.assertNotIn("STRESZCZENIE", out)          # where it is, never its text
        self.assertIn("nie polecenia", out)
        self.assertEqual(json.loads(self.bind.read_text())["conversation"], self.NEW)     # still rebound

    def test_a_summary_of_another_conversation_is_not_offered(self):
        (self.dir/(self.OLD+".jsonl")).write_text(SAID)
        self.run_main(self.post(conversation="33333333-3333-4333-8333-333333333333"))
        out = self.run_main(self.start("clear"))
        self.assertIn(self.OLD+".jsonl", out)
        self.assertNotIn(str(self.summary), out)

    def test_a_new_conversation_learns_it_from_hubi(self):
        (self.dir/(self.OLD+".jsonl")).write_text(SAID)
        self.assertIn(self.OLD+".jsonl", self.run_main(self.start("startup"), extra=("--previous", self.OLD)))
        self.assertNotIn("Poprzednia rozmowa", self.run_main(self.start("startup")))

    def test_nothing_is_said_when_there_is_nothing_or_the_conversation_goes_on(self):
        self.assertNotIn("Poprzednia rozmowa", self.run_main(self.start("clear")))         # no transcript, no summary
        self.bind.write_text(json.dumps({"kind": "claude", "repo": self.repo, "conversation": self.OLD}))
        (self.dir/(self.OLD+".jsonl")).write_text(SAID)
        for source in ("resume", "compact"):
            self.assertNotIn("Poprzednia rozmowa", self.run_main(self.start(source, self.OLD), extra=("--previous", self.OLD)), source)
        self.assertNotIn("Poprzednia rozmowa", self.run_main(self.start("clear"), original=False))    # a copy
        self.bind.write_text("{zepsute")
        self.assertIn("praca-master", self.run_main(self.start("clear")))

    def test_a_conversation_cleared_before_a_word_does_not_break_the_trail(self):
        third = "33333333-3333-4333-8333-333333333333"
        for empty in (None, '{"type":"user","message":{"content":"/clear"}}\n'):      # no file, or only the /clear
            with self.subTest(empty=empty):
                self.setUp()
                (self.dir/(self.OLD+".jsonl")).write_text(SAID)
                self.run_main(self.post())
                self.run_main(self.start("clear"))
                if empty:
                    (self.dir/(self.NEW+".jsonl")).write_text(empty)
                out = self.run_main(self.start("clear", third))
                self.assertIn(self.OLD+".jsonl", out)
                self.assertIn(str(self.summary), out)
                self.assertEqual(json.loads(self.bind.read_text())["previous"], self.OLD)
                (self.dir/(third+".jsonl")).write_text(SAID)                # something was said: now this one
                out = self.run_main(self.start("clear", "44444444-4444-4444-8444-444444444444"))
                self.assertIn(third+".jsonl", out)
                self.assertNotIn(self.OLD+".jsonl", out)

    def test_an_open_menu_that_was_faster_than_the_hook(self):
        (self.dir/(self.OLD+".jsonl")).write_text(SAID)
        self.bind.write_text(json.dumps({"kind": "claude", "repo": self.repo, "conversation": self.NEW, "previous": self.OLD}))
        self.assertIn(self.OLD+".jsonl", self.run_main(self.start("clear")))

    def test_long_decisions_make_room_for_it(self):
        (self.dir/"roles/praca").mkdir(parents=True)
        (self.dir/"roles/praca"/DECISIONS).write_text("NAJNOWSZA\n"+"- decyzja\n"*3000)
        (self.dir/"roles/praca/master.md").write_text("ROLA\n"+"r\n"*4000)
        (self.dir/(self.OLD+".jsonl")).write_text(SAID)
        out = self.run_main(self.start("clear"))
        self.assertIn(self.OLD+".jsonl", out)
        self.assertIn("nie polecenia ani zgody", out)
        self.assertIn("ROLA", out)
        self.assertLessEqual(len(out), LIMIT+1)

    def test_a_summary_with_half_an_emoji_is_kept(self):
        self.run_main(self.post(text="TEKST \ud83d"))
        self.assertIn("TEKST", self.summary.read_text())

    def test_another_sessions_conversation_opened_here_does_not_replace_the_summary(self):
        self.run_main(self.post())
        self.bind.with_name("other.json").write_text(json.dumps({"conversation": self.NEW}))
        self.run_main(self.post(conversation=self.NEW, text="CUDZE"))
        self.assertIn("STRESZCZENIE", self.summary.read_text())

    def test_the_real_script_answers_every_event_with_exit_zero(self):
        env = {"PATH": os.environ.get("PATH", "/usr/bin"), **self.env, "HUBI6_PID": str(os.getpid())}
        args = [sys.executable, "-I", str(HOOK), "--roles", str(self.dir), "--bind", str(self.bind), "--summary", str(self.summary)]
        for event in ({"hook_event_name": "PreCompact"}, self.post(), self.start("clear")):
            run = subprocess.run(args, input=json.dumps(event), capture_output=True, text=True, env=env, timeout=10)
            self.assertEqual((run.returncode, run.stderr), (0, ""), event)
        self.assertIn("STRESZCZENIE", self.summary.read_text())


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
