"""Each session name owns one Claude conversation. Storage on fakes; agent arguments only under the lab UID."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from hubi6.config import Config
from hubi6.core.model import HubiError, Record, State, display_name, key_id
from hubi6.services import App, newest_codex_conversation
from hubi6.storage import Store
from tests_v6.support import LAB, bootstrap, repo
from tests_v6.test_menu import ref
from tests_v6.test_runtime import wait_for

U1 = "0b0e6f5c-1d2a-4c3b-8e9f-0a1b2c3d4e5f"
U2 = "9f8e7d6c-5b4a-4321-8fed-cba987654321"
U3 = "01a1620d-93e6-7022-a280-f0e7b9712c4d"


def codex_file(day, conversation, cwd, *, n=0, written=None, **meta):
    """A Codex conversation file as Codex 0.163 writes it: session_meta first."""
    day.mkdir(parents=True, exist_ok=True)
    path = day/f"rollout-2026-10-22T05-20-{n:02d}-{conversation}.jsonl"
    payload = {"id": conversation, "cwd": cwd, "source": "cli", "thread_source": "user", **meta}
    path.write_text(json.dumps({"type": "session_meta", "payload": payload})+"\n"+'{"type":"event_msg"}\n')
    if written is not None:
        os.utime(path, (written, written))
    return path


class CodexFileTests(unittest.TestCase):
    """Which open file is the session's Codex conversation."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        self.base = os.path.realpath(tmp)+"/sessions"
        self.day = Path(self.base)/"2026/10/22"

    def pick(self, *paths, cwd="/r"):
        return newest_codex_conversation([str(p) for p in paths], self.base, cwd)

    def test_the_conversation_written_last_counts(self):
        # After /new Codex keeps the old file open too; the one it writes now wins.
        old = codex_file(self.day, U1, "/r", n=1, written=1000)
        new = codex_file(self.day, U2, "/r", n=2, written=2000)
        self.assertEqual(self.pick(old, new), U2)
        os.utime(old, (3000, 3000))                    # back to the old one (/resume in Codex)
        self.assertEqual(self.pick(old, new), U1)
        self.assertIsNone(self.pick())

    def test_files_that_are_not_this_sessions_conversation_never_count(self):
        main = codex_file(self.day, U1, "/r", n=1, written=1000)
        others = [
            codex_file(self.day, U2, "/elsewhere", n=2, written=2000),            # another repository
            # A helper agent's thread: Codex 0.163 marks it both ways; either one is enough.
            codex_file(self.day, U3, "/r", n=3, written=2000, thread_source="subagent"),
            codex_file(self.day, U2, "/r", n=6, written=2000,
                       source={"subagent": {"thread_spawn": {"parent_thread_id": U1}}}),
        ]
        mismatch = self.day/f"rollout-2026-10-22T05-20-04-{U3}.jsonl"
        mismatch.write_text(json.dumps({"type": "session_meta", "payload": {"id": U2, "cwd": "/r"}})+"\n")
        broken = self.day/f"rollout-2026-10-22T05-20-05-{U3}.jsonl"
        broken.write_text("{oops\n")
        listed = self.day/f"rollout-2026-10-22T05-20-07-{U2}.jsonl"
        listed.write_text("[1]\n")                     # JSON, but not an object
        outside = codex_file(Path(self.base).parent/"elsewhere", U2, "/r", written=2000)
        plain = Path(self.base)/"history.jsonl"
        plain.write_text("{}\n")
        for other in [*others, mismatch, broken, listed, outside, plain, self.day/"missing.jsonl", "socket:[1]"]:
            with self.subTest(other=str(other)[-40:]):
                self.assertEqual(self.pick(main, other), U1)
                self.assertIsNone(self.pick(other))


class BindingStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        base = Path(tmp)
        os.chmod(base, 0o700)
        (base/"run").mkdir(mode=0o700)
        self.store = Store(replace(Config.load(), state_base=base/"state", runtime_base=base/"run"))

    def record(self, instance="primary", name="praca"):
        return Record("a"*20, os.getuid(), "claude", instance, key_id("claude", ref(name).path, instance), "b"*16, ref(name))

    def test_binding_survives_and_is_per_name(self):
        main, rev = self.record(), self.record("rev")
        self.assertIsNone(self.store.conversation(main.key))
        self.store.bind_conversation(main, U1)
        self.store.bind_conversation(rev, U2)
        self.assertEqual((self.store.conversation(main.key), self.store.conversation(rev.key)), (U1, U2))
        path = self.store.c.conversations/(main.key+".json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_newest_binding_first_and_rebinding_replaces(self):
        main, rev = self.record(), self.record("rev")
        self.store.bind_conversation(main, U1)
        time.sleep(.01)
        self.store.bind_conversation(rev, U2)
        self.assertEqual([b["instance"] for b in self.store.bindings()], ["rev", "primary"])
        time.sleep(.01)
        self.store.bind_conversation(main, U2)
        self.assertEqual([b["instance"] for b in self.store.bindings()], ["primary", "rev"])
        self.assertEqual(self.store.conversation(main.key), U2)

    def test_the_previous_conversation_is_kept_until_something_is_said_in_the_new_one(self):
        # An open menu binds the conversation after /clear, sometimes before the hook does.
        projects = Path(self.store.c.state_base).parent/"claude/projects/x"
        projects.mkdir(parents=True)
        main = self.record()
        with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(projects.parent.parent)):
            self.store.bind_conversation(main, U1)
            (projects/(U1+".jsonl")).write_text('{"type": "assistant"}\n')
            for _ in range(2):                         # binding the same one again keeps it
                self.store.bind_conversation(main, U2)
                self.assertEqual(self.store.binding(main.key)["previous"], U1)
            self.store.bind_conversation(main, U3)     # nothing was said in U2
            self.assertEqual(self.store.previous_conversation(main.key), U1)
            (projects/(U3+".jsonl")).write_text('{"type":"assistant"}\n')
            self.assertEqual(self.store.previous_conversation(main.key), U3)

    def test_damaged_binding_is_an_actionable_error_and_skipped_in_lists(self):
        main = self.record()
        self.store.bind_conversation(main, U1)
        path = self.store.c.conversations/(main.key+".json")
        for content in ("{oops", json.dumps({"conversation": "not-a-uuid", "kind": "claude", "repo": "/x", "instance": "primary"})):
            with self.subTest(content=content[:10]):
                path.write_text(content)
                with self.assertRaisesRegex(HubiError, "start a new conversation"):
                    self.store.conversation(main.key)
                self.assertEqual(self.store.bindings(), [])
        with self.assertRaises(HubiError):
            self.store.bind_conversation(main, "../../etc")

    def test_binding_filed_under_another_name_is_refused(self):
        main, other = self.record(), self.record("x")
        self.store.bind_conversation(main, U1)
        source = self.store.c.conversations/(main.key+".json")
        (self.store.c.conversations/(other.key+".json")).write_bytes(source.read_bytes())
        os.chmod(self.store.c.conversations/(other.key+".json"), 0o600)
        with self.assertRaisesRegex(HubiError, "start a new conversation"):
            self.store.conversation(other.key)             # never another name's conversation
        self.assertEqual([b["instance"] for b in self.store.bindings()], ["primary"])

    def test_a_new_conversation_forgets_the_saved_one(self):
        main = self.record()
        self.store.bind_conversation(main, U1)
        self.store.unbind_conversation(main.key)
        self.assertIsNone(self.store.conversation(main.key))
        self.store.unbind_conversation(main.key)      # nothing saved: no error

    def test_odd_claude_session_file_means_unknown(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp/"sessions").mkdir()
        w = SimpleNamespace(session=SimpleNamespace(pid=os.getpid()), record=SimpleNamespace(repo=SimpleNamespace(path="/r")))
        app = App(self.store.c)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(tmp)}):
            for content in ("[1]", '"x"', "{oops"):
                with self.subTest(content=content):
                    (tmp/"sessions"/f"{os.getpid()}.json").write_text(content)
                    self.assertIsNone(app.claude_conversation(w))

    def test_default_name_is_one_everywhere(self):
        self.assertEqual((display_name("primary"), display_name("rev")), ("1", "rev"))


@unittest.skipUnless(LAB, "agent arguments only under the disposable UID")
class ConversationRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bootstrap()

    def setUp(self):
        self.app = App(Config.load())
        name = "conv-"+self._testMethodName
        shutil.rmtree(Path.home()/"repos"/name, ignore_errors=True)
        self.path = repo(name)
        shutil.rmtree(self.app.c.conversations, ignore_errors=True)
        self.projects = Path.home()/".claude/projects/-lab"
        self.projects.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        for w in self.app.runtime_snapshot().workloads:
            self.app.stop(w.record.id, repair=True)
        shutil.rmtree(Path.home()/".claude/projects", ignore_errors=True)
        shutil.rmtree(Path.home()/".claude/sessions", ignore_errors=True)
        shutil.rmtree(Path.home()/".codex", ignore_errors=True)

    def run_agent(self, kind="claude", instance="primary", resume=False, marker=False):
        """Start, read the agent's argv and env from its marker, stop. Returns (argv tail, env[, marker])."""
        before = set(self.path.glob(".agent-*"))
        r = self.app.start(kind, str(self.path), instance, resume)
        path = wait_for(lambda: next(iter(set(self.path.glob(".agent-*"))-before), None))
        data = json.loads(wait_for(lambda: path.read_text()))
        self.app.stop(r.id)
        return (data["argv"][1:], data["env"], {**data, "pid": int(path.name.split("-")[1])}) if marker else (data["argv"][1:], data["env"])

    def saved(self, instance="primary", kind="claude"):
        return self.app.store.conversation(key_id(kind, str(self.path), instance))

    def test_new_conversation_gets_a_fixed_id_and_resume_returns_to_it(self):
        args, env = self.run_agent()
        self.assertEqual(env["HUBI6_NAME"], "1")
        self.assertEqual(args[-2], "--session-id")
        first = args[-1]
        self.assertEqual(self.saved(), first)
        (self.projects/(first+".jsonl")).write_text("{}\n")      # Claude writes it on the first message
        args, _ = self.run_agent(resume=True)
        self.assertEqual(args[-2:], ["--resume", first])
        self.assertEqual(self.saved(), first)
        args, _ = self.run_agent(resume=True)                     # again: still the same conversation
        self.assertEqual(args[-2:], ["--resume", first])

    def test_saved_but_never_written_conversation_starts_fresh_on_resume(self):
        args, _ = self.run_agent()
        first = args[-1]
        args, _ = self.run_agent(resume=True)                     # no transcript: nothing to resume
        self.assertEqual(args[-2], "--session-id")
        self.assertNotEqual(args[-1], first)
        self.assertEqual(self.saved(), args[-1])

    def test_names_never_share_a_conversation(self):
        main, _ = self.run_agent()
        rev, env = self.run_agent(instance="rev")
        self.assertEqual(env["HUBI6_NAME"], "rev")
        self.assertNotEqual(main[-1], rev[-1])
        for conversation in (main[-1], rev[-1]):
            (self.projects/(conversation+".jsonl")).write_text("{}\n")
        self.assertEqual(self.run_agent(instance="rev", resume=True)[0][-2:], ["--resume", rev[-1]])
        self.assertEqual(self.run_agent(resume=True)[0][-2:], ["--resume", main[-1]])
        self.assertEqual(self.app.resumable("claude", str(self.path)), ["rev", "primary"])

    def test_name_without_a_saved_conversation_offers_claudes_own_list(self):
        args, _ = self.run_agent(instance="stary", resume=True)
        self.assertEqual(args[-1], "--resume")
        self.assertNotIn("--session-id", args)
        self.assertIsNone(self.saved("stary"))

    def test_new_conversation_replaces_the_saved_one(self):
        first = self.run_agent()[0][-1]
        (self.projects/(first+".jsonl")).write_text("{}\n")
        second = self.run_agent()[0][-1]
        self.assertNotEqual(first, second)
        self.assertEqual(self.saved(), second)

    def follow(self, conversation, *, transcript=True, cwd=None, pid=None, instance="primary"):
        """A running session whose Claude moved to another conversation (/clear); returns its record."""
        before = set(self.path.glob(".agent-*"))
        r = self.app.start("claude", str(self.path), instance)
        marker = wait_for(lambda: next(iter(set(self.path.glob(".agent-*"))-before), None))
        agent = int(marker.name.split("-")[1])
        sessions = Path.home()/".claude/sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions/f"{agent}.json").write_text(json.dumps({"pid": pid or agent, "sessionId": conversation,
                                                          "cwd": cwd or str(self.path)}))
        if transcript:
            (self.projects/(conversation+".jsonl")).write_text("{}\n")
        return r

    def test_clear_in_claude_moves_the_name_to_the_new_conversation_at_stop(self):
        r = self.follow(U2)
        self.assertNotEqual(self.saved(), U2)
        self.app.stop(r.id)
        self.assertEqual(self.saved(), U2)
        self.assertEqual(self.run_agent(resume=True)[0][-2:], ["--resume", U2])

    def test_capture_after_attach_needs_a_matching_file_and_transcript(self):
        for kw in ({"transcript": False}, {"cwd": "/elsewhere"}, {"pid": 1}):
            with self.subTest(**kw):
                r = self.follow(U2, **kw)
                first = self.saved()
                self.app.capture_conversations()
                self.assertEqual(self.saved(), first)
                self.app.stop(r.id)
                self.assertEqual(self.saved(), first)
        r = self.follow(U2)
        self.app.capture_conversations()                     # what App.attach does on return
        self.assertEqual(self.saved(), U2)
        self.app.stop(r.id)

    def test_never_moves_a_name_onto_another_names_conversation(self):
        first = self.run_agent()[0][-1]                       # "1" holds this conversation
        r = self.follow(first, instance="rev")              # in "rev" the owner opens it from Claude's list
        rev = self.saved("rev")
        self.assertNotEqual(rev, first)
        self.app.stop(r.id)
        self.assertEqual((self.saved(), self.saved("rev")), (first, rev))   # still one name per conversation

    def test_codex_without_a_saved_conversation_shows_its_list(self):
        args, env = self.run_agent("codex", resume=True)
        self.assertEqual(args[-1], "resume")
        self.assertEqual(env["HUBI6_NAME"], "1")
        self.assertEqual(self.app.resumable("codex", str(self.path)), [])

    def codex_files(self, *conversations, **meta):
        day, cwd = Path.home()/".codex/sessions/2026/10/22", meta.pop("cwd", str(self.path))
        return [codex_file(day, c, cwd, n=n, **meta) for n, c in enumerate(conversations)]

    def codex_running(self, *files, instance="primary"):
        """A running Codex session that keeps these conversation files open, as Codex does."""
        before = set(self.path.glob(".agent-*"))
        (self.path/".open").write_text("\n".join(map(str, files)))
        r = self.app.start("codex", str(self.path), instance)
        marker = wait_for(lambda: next(iter(set(self.path.glob(".agent-*"))-before), None))
        opened = self.path/(".opened-"+marker.name.split("-")[1])
        wait_for(lambda: opened.exists() and opened.read_text() == str(len(files)))
        return r

    def test_codex_resume_returns_to_the_conversation_it_wrote(self):
        r = self.codex_running(*self.codex_files(U3))
        self.assertIsNone(self.saved(kind="codex"))
        self.app.stop(r.id)                                   # noted before it ends
        self.assertEqual(self.saved(kind="codex"), U3)
        self.assertEqual(self.app.resumable("codex", str(self.path)), ["primary"])
        (self.path/".open").unlink()
        args, _ = self.run_agent("codex", resume=True)
        self.assertEqual(args[-2:], ["resume", U3])
        args, _ = self.run_agent("codex", resume=True)        # again: still the same conversation
        self.assertEqual(args[-2:], ["resume", U3])

    def test_new_codex_conversation_replaces_the_saved_one(self):
        # Review of #14: after a new conversation ended by /exit, resume silently opened the older one.
        path, = self.codex_files(U3)
        self.app.stop(self.codex_running(path).id)
        self.assertEqual(self.saved(kind="codex"), U3)
        (self.path/".open").unlink()
        self.run_agent("codex")                              # a new conversation Hubi never got to note
        self.assertIsNone(self.saved(kind="codex"))
        args, _ = self.run_agent("codex", resume=True)
        self.assertEqual(args[-1], "resume")                 # Codex's list, never the older U3
        self.assertNotIn(U3, args)

    def test_a_codex_stopped_by_a_limit_is_told_to_go_on(self):
        from hubi6 import codex_resume as cr
        path, = self.codex_files(U3)
        r = self.codex_running(path)
        cr.save(self.app.c, {"since": time.time()-60})
        ready = {"status": "ok", "five_left": "100", "five_reset": "1", "week_left": "50", "week_reset": "1", "allowed": "true"}

        def tick(tell=self.fail, typed=lambda w: 0):
            return cr.tick(self.app, limits=lambda: ready, tell=tell, typed=typed)

        def pane():
            session = next(w.session for w in self.app.runtime_snapshot().workloads if w.record.id == r.id)
            return self.app.tmux.command("capture-pane", "-p", "-J", "-t", session.pane).stdout
        self.assertEqual(tick(), [])                          # it only works
        with open(path, "a") as f:
            for payload in ({"type": "task_started", "turn_id": "t1"},
                            {"type": "task_complete", "turn_id": "t1", "completed_at": int(time.time()),
                             "error": {"message": "limit", "codex_error_info": "usage_limit_exceeded"}}):
                f.write(json.dumps({"type": "event_msg", "payload": payload})+"\n")
        self.assertEqual(tick(typed=None), [])                # a session started just now counts as used just now
        told = []
        self.assertEqual(tick(told.append), [])               # no Codex input field on this screen
        self.assertEqual(len(told), 1)
        with mock.patch.object(cr, "input_empty", lambda screen, x, y: isinstance(screen, str)):
            self.assertEqual(tick(), [f"Codex {self.path.name}: wysłano „kontynuuj”"])
        wait_for(lambda: "Limit Codexa jest już odnowiony" in pane())
        self.assertEqual(tick(), [])                          # once per stop

    def test_a_codex_answer_comes_back_to_the_claude_that_asked(self):
        from hubi6 import codex_reply, codex_resume
        path, = self.codex_files(U3)
        self.codex_running(path)
        before = set(self.path.glob(".agent-*"))
        asker = self.app.start("claude", str(self.path), "master")
        agent = wait_for(lambda: next(iter(set(self.path.glob(".agent-*"))-before), None))
        env = json.loads(wait_for(lambda: agent.read_text()))["env"]
        sessions = Path.home()/".claude/sessions"
        sessions.mkdir(parents=True, exist_ok=True)

        def talks_in(conversation):
            pid = int(agent.name.split("-")[1])
            (sessions/f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": conversation, "cwd": str(self.path), "status": "idle"}))

        def pane():
            session = next(w.session for w in self.app.runtime_snapshot().workloads if w.record.id == asker.id)
            return self.app.tmux.command("capture-pane", "-p", "-J", "-t", session.pane).stdout
        talks_in(U1)
        with mock.patch.object(codex_reply, "enabled", lambda c: True):
            message, request = codex_reply.ask(self.app, str(self.path), "primary", "review", env, is_copy=lambda env: False)
        self.assertEqual(request["from"]["conversation"], U1)
        codex_reply.note(self.app, request)
        with open(path, "a") as f:
            for kind, payload in (("event_msg", {"type": "task_started", "turn_id": "t1"}),
                                  ("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": message}]}),
                                  ("event_msg", {"type": "task_complete", "turn_id": "t1", "completed_at": 1, "last_agent_message": "PEŁNY RAPORT"})):
                f.write(json.dumps({"type": kind, "payload": payload})+"\n")
        told = []

        def tick():
            return codex_reply.tick(self.app, tell=told.append, typed=lambda w: 0)
        with mock.patch.object(codex_reply, "claude_empty", lambda screen, x, y: isinstance(screen, str)), \
                mock.patch.object(codex_reply, "input_empty", codex_resume.input_empty):
            talks_in(U2)                                      # /clear came in between
            tick()
            self.assertEqual(len(told), 1)
            self.assertNotIn("odpowiedź na zlecenie", pane())
            talks_in(U1)
            self.assertEqual(len(tick()), 1)
        wait_for(lambda: "odpowiedź na zlecenie "+request["number"] in pane())
        report = codex_reply.folder(self.app.c)/(request["number"]+".md")
        self.assertEqual(report.read_text(), "PEŁNY RAPORT\n")
        self.assertNotIn("PEŁNY RAPORT", pane())
        self.assertEqual(codex_reply.requests(self.app.c), [])

    def test_codex_follows_the_conversation_it_writes_now(self):
        old, new = self.codex_files(U1, U2)
        os.utime(old, (1000, 1000))
        r = self.codex_running(old, new)                     # /new in Codex: both files stay open
        self.app.capture_conversations()                     # what App.attach does on return
        self.assertEqual(self.saved(kind="codex"), U2)
        os.utime(new, (500, 500))                            # back to the old one, which it writes again
        self.app.send("codex", str(self.path), "primary", "dalej")   # a tool's message notes it too
        self.assertEqual(self.saved(kind="codex"), U1)
        self.app.stop(r.id)

    def test_codex_never_takes_another_repositorys_or_a_helpers_conversation(self):
        files = self.codex_files(U1, cwd="/elsewhere")+self.codex_files(U2, thread_source="subagent")
        r = self.codex_running(*files)
        self.app.stop(r.id)
        self.assertIsNone(self.saved(kind="codex"))

    def test_codex_saved_conversation_that_is_gone_shows_the_list(self):
        path, = self.codex_files(U3)
        self.app.stop(self.codex_running(path).id)
        (self.path/".open").unlink()
        path.unlink()
        args, _ = self.run_agent("codex", resume=True)
        self.assertEqual(args[-1], "resume")
        self.assertNotIn(U3, args)

    def test_damaged_binding_refuses_resume_until_a_new_conversation(self):
        self.run_agent()
        path = self.app.c.conversations/(key_id("claude", str(self.path), "primary")+".json")
        path.write_text("{oops")
        with self.assertRaisesRegex(HubiError, "start a new conversation"):
            self.app.start("claude", str(self.path), "primary", True)
        args, _ = self.run_agent()
        self.assertEqual(self.saved(), args[-1])

    # Claude Code's session name and role hook (v7, stage 1)

    def test_claude_gets_its_hubi_name_and_the_role_hook_before_the_conversation_flags(self):
        roles = Path.home()/".config/hubi6/roles"/self.path.name
        roles.mkdir(parents=True, exist_ok=True)
        (roles/"master.md").write_text("KARTA MASTERA\n")
        try:
            args, env, data = self.run_agent(instance="master", marker=True)
        finally:
            shutil.rmtree(roles.parent)
        name = self.path.name+"-master"
        self.assertEqual(args[args.index("--name")+1], name)
        settings = json.loads(args[args.index("--settings")+1])
        command = settings["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        self.assertIn(" -I ", command)
        key = key_id("claude", str(self.path), "master")
        self.assertTrue(command.endswith(f"role_hook.py --roles {roles.parent} --bind {self.app.c.conversations/(key+'.json')}"
                                         f" --summary {self.app.c.state_base/'summaries'/(key+'.md')}"), command)
        self.assertNotIn("--model", args)
        self.assertEqual(settings["hooks"]["PostCompact"], settings["hooks"]["SessionStart"])
        self.assertEqual(settings["hooks"]["PreCompact"][0]["hooks"][0]["command"], command+" || :")
        # Light settings travel with the hooks; this repository has no Flutter.
        self.assertEqual((settings["autoCompactWindow"], settings["precomputeCompactionEnabled"]), (280000, False))
        self.assertEqual(settings["enabledPlugins"], {"dart-flutter@dart-flutter": False})
        self.assertNotIn("--remote-control", args)
        self.assertLess(args.index("--settings"), args.index("--session-id"))
        self.assertEqual(args[-2], "--session-id")
        # The worker's pid is the agent's (exec), so the agent's own hook gets the card,
        # at startup and after compaction, through a shell as Claude runs it.
        self.assertEqual(env["HUBI6_PID"], str(data["pid"]))
        for source in ("startup", "compact"):
            self.assertIn("„"+name+"”", data["hook"][source])
            self.assertIn("KARTA MASTERA", data["hook"][source], source)
        # The same command from another process (a /fork copy) is told it is a copy.
        out = subprocess.run(command, shell=True, input='{"source":"compact"}', capture_output=True, text=True,
                             env={**env, "CLAUDE_CODE_ENTRYPOINT": "cli"}, check=True).stdout
        self.assertIn("kopią", out)
        self.assertNotIn("KARTA MASTERA", out)

    def test_a_new_conversation_is_told_which_one_was_before_it(self):
        first, _ = self.run_agent()
        (self.projects/(first[-1]+".jsonl")).write_text('{"type":"assistant"}\n')
        second, _ = self.run_agent()
        third, _ = self.run_agent()                    # nothing was said in the second
        command = lambda args: json.loads(args[args.index("--settings")+1])["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        self.assertNotIn("--previous", command(first))
        self.assertTrue(command(second).endswith("--previous "+first[-1]), command(second))
        self.assertTrue(command(third).endswith("--previous "+first[-1]), command(third))
        (self.projects/(third[-1]+".jsonl")).write_text("{}\n")
        back, _ = self.run_agent(resume=True)
        self.assertNotIn("--previous", command(back))      # the same conversation goes on

    def test_a_session_is_told_about_search_only_when_it_is_on(self):
        from hubi6 import search
        command = lambda args: json.loads(args[args.index("--settings")+1])["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        first, _ = self.run_agent()
        self.assertNotIn("--search", command(first))
        program = search.program(self.app.c)
        program.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.addCleanup(shutil.rmtree, program.parent)
        program.write_text("")
        second, _ = self.run_agent()
        self.assertTrue(command(second).endswith(" --search on"), command(second))

    def test_resume_renames_to_the_hubi_name(self):
        first, _ = self.run_agent()
        (self.projects/(first[-1]+".jsonl")).write_text("{}\n")
        args, _ = self.run_agent(resume=True)
        self.assertEqual(args[-2:], ["--resume", first[-1]])
        self.assertEqual(args[args.index("--name")+1], self.path.name+"-1")

    def test_two_live_sessions_never_share_a_claude_name(self):
        a = repo("nm-a")
        ab = repo("nm-a-b")
        r = self.app.start("claude", str(a), "b-c")
        try:
            with self.assertRaisesRegex(HubiError, "Claude session name nm-a-b-c is taken"):
                self.app.start("claude", str(ab), "c")
            # A Codex session of the same name is not a Claude address.
            self.app.stop(self.app.start("codex", str(ab), "c").id)
        finally:
            self.app.stop(r.id)
        self.app.stop(self.app.start("claude", str(ab), "c").id)   # free once the first one stopped
        # Review #19 3: two simultaneous starts of the same finished name; exactly one wins.
        import threading
        results = {}
        def go(path, name):
            try:
                results[name] = self.app.start("claude", str(path), name)
            except HubiError as e:
                results[name] = e
        for _ in range(3):
            threads = [threading.Thread(target=go, args=(a, "b-c")), threading.Thread(target=go, args=(ab, "c"))]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            started = [r for r in results.values() if not isinstance(r, Exception)]
            self.assertEqual(len(started), 1, results)
            for r in started:
                self.app.stop(r.id)
            results.clear()

    def test_claude_flags_can_be_turned_off_and_remote_control_on(self):
        conf = Path.home()/".config/hubi6/config.toml"
        saved = conf.read_text()
        try:
            conf.write_text(saved+"\n[claude]\nnames = false\nrole_hook = false\nremote_control = true\n")
            self.app = App(Config.load())
            args, _ = self.run_agent(instance="rc")
            self.assertNotIn("--name", args)
            self.assertNotIn("hooks", json.loads(args[args.index("--settings")+1]))
            (conf.parent/"lekko.toml").write_text("enabled = false\n")
            args, _ = self.run_agent(instance="rc")
            self.assertNotIn("--settings", args)
            self.assertEqual(args[args.index("--remote-control")+1], self.path.name+"-rc")
        finally:
            conf.write_text(saved)
            (conf.parent/"lekko.toml").unlink(missing_ok=True)
            self.app = App(Config.load())

    def test_sessions_come_back_after_a_host_restart_each_in_its_conversation(self):
        from hubi6 import autostart
        autostart.path(self.app.c).unlink(missing_ok=True)
        claude, _ = self.run_agent(instance="master")                 # started and stopped: not wanted
        (self.projects/(claude[-1]+".jsonl")).write_text("{}\n")
        before = set(self.path.glob(".agent-*"))
        live = [self.app.start("claude", str(self.path), "master", resume=True),
                self.app.start("codex", str(self.path), "c"),
                self.app.start("terminal", str(self.path), "t")]
        stopped = self.app.start("claude", str(self.path), "zamknieta")
        self.app.stop(stopped.id)
        self.assertEqual(set(autostart.load(self.app.c)), {r.key for r in live})
        wait_for(lambda: len(set(self.path.glob(".agent-*"))-before) >= 2)
        # A host restart: every scope and the tmux server are gone.
        old = self.app.snapshot().server_pid
        for r in live:
            subprocess.run(["systemctl", "--user", "stop", r.scope], check=False)
        self.app.tmux.command("kill-server")
        wait_for(lambda: self.app.snapshot().runtime_health == "OK" and self.app.snapshot().server_pid != old)
        # After a restart Hubi hides records with neither a scope nor a tmux session.
        gone = {w.record.key: w.state for w in self.app.snapshot().workloads}
        self.assertFalse({gone.get(r.key) for r in live} & {State.RUNNING, State.ATTACHED}, gone)
        before = set(self.path.glob(".agent-*"))
        started, failed = autostart.restore(self.app, pause=0, say=lambda _: None)
        self.assertEqual((len(started), failed), (3, []))
        states = {w.record.key: w.state for w in self.app.snapshot().workloads}
        self.assertEqual({states.get(r.key) for r in live}, {State.RUNNING})
        self.assertNotIn(stopped.key, states)
        markers = wait_for(lambda: (lambda m: m if len(m) >= 2 else None)(set(self.path.glob(".agent-*"))-before))
        argvs = [json.loads(wait_for(lambda m=m: m.read_text()))["argv"] for m in markers]
        self.assertIn(["--resume", claude[-1]], [a[-2:] for a in argvs])   # Claude back in its own conversation
        self.assertIn("resume", [a[-1] for a in argvs])                   # Codex: its own, or its list
        self.assertEqual(autostart.restore(self.app, pause=0, say=lambda _: None), ([], []))   # again: nothing to do
        for w in self.app.snapshot().workloads:
            self.app.stop(w.record.id)
        self.assertEqual(autostart.load(self.app.c), {})


if __name__ == "__main__":
    unittest.main()
