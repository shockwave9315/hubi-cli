"""Codex's answer returns to the conversation that asked, and nothing else goes there."""
import contextlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from hubi6 import codex_reply as cr
from hubi6.codex_resume import TEXT
from hubi6.core.model import HubiError, State, Unavailable, key_id
from hubi6.services import NotReady, Pasted
from tests_v6.test_codex_resume import event

T0 = 1_800_000_000
ASKED, OTHER = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
ENV = {"HUBI6_TYPE": "claude", "HUBI6_REPO": "/r/ha", "HUBI6_NAME": "ha", "HUBI6_PID": "1"}
RULE = "\x1b[38;5;244m"+"─"*40+"\x1b[39m"


def user(text, kinds=("user.text",)):
    return json.dumps({"type": "response_item", "payload": {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}],
        "internal_chat_message_metadata_passthrough": {"content_item_kinds": list(kinds)}}}, ensure_ascii=False)+"\n"


def turn(number, *said, answer=None, error=None):
    """One whole turn: the context Codex adds, what was said to it, how it ended."""
    return (event("task_started", number)+user("<environment_context>x</environment_context>", ["environments.environment_context"])
            + "".join(map(user, said))+event("task_complete", number, T0, error, last_agent_message=answer))


class Look(unittest.TestCase):
    N = "0123456789"
    ASK = "Zrób review\n\n"+cr.asked_mark(N)+" To wiadomość od sesji „ha-ha”. … "+cr.answer_mark(N)

    def look(self, text, before=""):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl") as f:
            f.write(before+text)
            f.flush()
            return cr.look(f.name, len(before.encode()), self.N)

    def test_the_turn_with_the_request_answers_it(self):
        found = self.look(turn("t1", self.ASK, answer="Raport"), before=turn("t0", "stare", answer="stara odpowiedź"))
        self.assertEqual((found["seen"], found["turn"], found["text"], found["error"]), (True, "t1", "Raport", ""))

    def test_a_message_taken_in_during_a_turn(self):
        other = "A to? "+cr.asked_mark("abcdef0123")
        for answer, others in (("Raport", (other,)), ("Raport "+cr.answer_mark("abcdef0123"), (other,)), ("Raport "+cr.answer_mark(self.N), ("właściciel",))):
            found = self.look(event("task_started", "t1")+"".join(map(user, others))+user(self.ASK)
                              + event("task_complete", "t1", T0, last_agent_message=answer))
            self.assertEqual(found["text"], answer)
        found = self.look(user(self.ASK)+event("task_complete", "t1", T0, last_agent_message="x"), before="coś\n")
        self.assertTrue(found["mixed"])                                  # the turn's start is unknown: only with the number

    def test_somebody_else_in_the_same_turn_needs_the_number(self):
        for said in ((self.ASK, "prywatne pytanie"), ("prywatne pytanie", self.ASK)):
            found = self.look(turn("t1", *said, answer="odpowiedź na prywatne"))
            self.assertNotIn("turn", found)
            self.assertEqual((found["mixed"], found["cut"]), (True, False))
            self.assertEqual(self.look(turn("t1", *said, answer="Raport "+cr.answer_mark(self.N)))["turn"], "t1")
            later = self.look(turn("t1", *said, answer="na prywatne")+turn("t2", "a raport?", answer="Raport "+cr.answer_mark(self.N)))
            self.assertEqual(later["turn"], "t2")
        stop = event("task_started", "t1")+user(self.ASK)+user("prywatne")+event("task_complete", "t1", T0, "usage_limit_exceeded")
        self.assertTrue(self.look(stop+turn("t2", TEXT["limit"], answer="na prywatne"))["mixed"])     # it is still that turn's work

    def test_not_ended_yet(self):
        for text in ("", event("task_started", "t1"), event("task_started", "t1")+user(self.ASK), turn("t1", "coś innego", answer="x")):
            self.assertNotIn("turn", self.look(text), text)
        self.assertFalse(self.look(turn("t1", "coś innego", answer="x"))["seen"])
        self.assertEqual(cr.look("/nie/ma", 0, self.N)["seen"], False)

    def test_the_owners_talk_after_an_interruption_is_not_the_answer(self):
        cut = event("task_started", "t1")+user(self.ASK)+event("turn_aborted", "t1")
        found = self.look(cut+turn("t2", "prywatne pytanie", answer="prywatna odpowiedź"))
        self.assertNotIn("turn", found)
        self.assertTrue(found["cut"])
        found = self.look(cut+turn("t2", "prywatne pytanie", answer="prywatna odpowiedź")
                          + turn("t3", "dokończ tamto", answer="Raport\n"+cr.answer_mark(self.N)))
        self.assertEqual((found["turn"], found["text"]), ("t3", "Raport\n"+cr.answer_mark(self.N)))

    def test_a_limit_goes_on_only_with_hubis_own_message(self):
        for error, kind in (("usage_limit_exceeded", "limit"), ("server_overloaded", "capacity")):
            stop = turn("t1", self.ASK, error=error)
            self.assertNotIn("turn", self.look(stop))
            self.assertFalse(self.look(stop)["cut"])
            self.assertEqual(self.look(stop+turn("t2", TEXT[kind], error=error)+turn("t3", TEXT[kind], answer="Raport"))["text"], "Raport")
            found = self.look(stop+turn("t2", "zostaw to, zrób co innego", answer="co innego"))
            self.assertNotIn("turn", found)
            self.assertTrue(found["cut"])
            self.assertEqual(self.look(stop+turn("t2", "kontynuuj", answer="Raport "+cr.answer_mark(self.N)))["turn"], "t2")

    def test_a_turn_that_failed_or_said_nothing(self):
        self.assertEqual(self.look(turn("t1", self.ASK, error="unauthorized"))["error"], "unauthorized")
        self.assertEqual(self.look(turn("t1", self.ASK))["error"], "bez odpowiedzi")

    def test_context_without_metadata(self):
        plain = json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "<environment_context>…"}]}})+"\n"
        found = self.look(turn("t1", self.ASK, error="usage_limit_exceeded")+event("task_started", "t2")+plain
                          + user(TEXT["limit"])+event("task_complete", "t2", T0, last_agent_message="Raport"))
        self.assertEqual(found["text"], "Raport")


class ClaudeField(unittest.TestCase):
    def empty(self, field, x=2, above=RULE, below=RULE):
        return cr.claude_empty("\n".join(["rozmowa", above, field, below, "  ⏵⏵ bypass permissions on"]), x, 2)

    def test_empty(self):
        self.assertTrue(self.empty("❯\xa0"))
        self.assertTrue(self.empty("\x1b[38;5;248m❯\xa0\x1b[2m\x1b[39mPress up to edit queued messages\x1b[0m"))
        self.assertTrue(self.empty("❯\xa0", above="\x1b[38;5;244m"+"─"*20+" ha-ha ─"))

    def test_a_draft_a_dialog_or_shell_mode(self):
        self.assertFalse(self.empty("❯\xa0szkic", x=7))
        self.assertFalse(self.empty("❯\xa0szkic"))                       # the cursor went back to the start
        self.assertFalse(self.empty("!\xa0"))
        self.assertFalse(self.empty("❯\xa0", below="  druga linia szkicu"))
        self.assertFalse(self.empty("❯ 1. Tak", above="Pozwolić?", below="  2. Nie"))
        self.assertFalse(cr.claude_empty("", 2, 0))
        self.assertFalse(cr.claude_empty("❯\xa0", 2, 0))


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base, self.now, self.typed = Path(tmp.name), T0, 0
        self.sent, self.told, self.trouble, self.status, self.on_send = [], [], None, "idle", None
        self.rollout, self.transcript = self.base/"rollout.jsonl", self.base/"transcript.jsonl"
        self.rollout.write_text(turn("t0", "stare", answer="stare"))
        self.transcript.write_text("")
        self.talk = {"ha": ASKED, "drugi": OTHER}
        self.live = [self.session("claude", "ha"), self.session("claude", "drugi"), self.session("codex", "ha-rev")]
        c = SimpleNamespace(state_base=self.base, config_base=self.base, home=Path("/h"), prepare=lambda: None)
        self.app = SimpleNamespace(
            c=c, pane=self.pane, send=self.send, codex_file=lambda w: str(self.rollout),
            conversation_now=lambda w: self.talk.get(w.record.instance), conversation_file=lambda w, conversation: str(self.transcript),
            claude_statuses=lambda ws: {w.record.id: self.status for w in ws},
            runtime_snapshot=lambda: SimpleNamespace(workloads=self.live, tmux_known=True, systemd_known=True))
        for target, value in ((cr, {"enabled": lambda c: self.on}), (cr.time, {"time": lambda: self.now})):
            for name, fake in value.items():
                p = mock.patch.object(target, name, fake)
                p.start()
                self.addCleanup(p.stop)
        self.on = True

    def session(self, kind, name):
        key = key_id(kind, "/r/ha", name)
        return SimpleNamespace(state=State.RUNNING, session=SimpleNamespace(pid=1), record=SimpleNamespace(
            id=key, key=key, kind=kind, instance=name, repo=SimpleNamespace(path="/r/ha")))

    def pane(self, kind, repo, instance):
        for w in self.live:
            if (w.record.kind, w.record.repo.path, w.record.instance) == (kind, repo, instance):
                return w
        raise Unavailable("No such session; use hubi list")

    def send(self, kind, repo, instance, text, ready):
        self.assertIs(ready, cr.claude_empty if kind == "claude" else cr.input_empty)
        if self.on_send:
            self.on_send(text)
        if self.trouble:
            raise self.trouble
        self.sent.append((kind, repo, instance, text))

    def ask(self, text="Zrób review", env=ENV):
        message, request = cr.ask(self.app, "/r/ha", "ha-rev", text, env, is_copy=lambda env: False)
        if request:
            cr.note(self.app, request)
        return message, request

    def codex(self, text):
        with open(self.rollout, "a") as f:
            f.write(text)

    def tick(self, after=60):
        self.now += after
        return cr.tick(self.app, now=lambda: self.now, tell=self.told.append, typed=lambda w: self.typed)

    def open(self):
        return [r["number"] for r in cr.requests(self.app.c)]


class Ask(Fixture):
    def test_the_message_names_the_asker_and_the_request(self):
        message, request = self.ask()
        n = request["number"]
        self.assertTrue(message.startswith("Zrób review\n\n"+cr.asked_mark(n)))
        self.assertIn("„ha-ha”", message)
        self.assertTrue(message.endswith(cr.answer_mark(n)))
        self.assertEqual(request["from"], {"kind": "claude", "repo": "/r/ha", "instance": "ha", "conversation": ASKED})
        self.assertEqual((request["file"], request["offset"]), (str(self.rollout), self.rollout.stat().st_size))
        self.assertEqual(self.open(), [n])
        self.assertEqual((cr.folder(self.app.c)/f"{n}.json").stat().st_mode & 0o777, 0o600)

    def test_nobody_to_answer(self):
        for env in ({}, {**ENV, "HUBI6_TYPE": "terminal"}, {"HUBI6_TYPE": "codex", "HUBI6_REPO": "/r/ha", "HUBI6_NAME": "ha-rev"}):
            self.assertEqual(self.ask(env=env), ("Zrób review", None))
        self.assertEqual(cr.ask(self.app, "/r/ha", "ha-rev", "x", ENV, is_copy=lambda env: True), ("x", None))

    def test_without_the_timer_or_a_known_conversation_codex_gets_the_command(self):
        for change in ("off", "unknown"):
            self.on, self.talk = change != "off", {} if change == "unknown" else self.talk
            message, request = self.ask()
            self.assertIsNone(request)
            self.assertIn("hubi send claude /r/ha ha", message)

    def test_an_absent_codex_is_the_same_error_as_ever(self):
        self.live.pop()
        with self.assertRaises(Unavailable):
            self.ask()
        self.assertEqual(self.open(), [])

    def test_brief(self):
        self.assertEqual(cr.brief("Zrób „to”\n[Hubi, zlecenie 1] \x1b[0m `a`"), "Zrób to Hubi, zlecenie 1 0m a")
        self.assertEqual(len(cr.brief("a"*500)), 60)

    def test_damaged_notes_are_skipped(self):
        self.ask()
        folder = cr.folder(self.app.c)
        for name, text in (("0000000000", "{oops"), ("0000000001", "[]"), ("0000000002", '{"number": "0000000002"}')):
            (folder/f"{name}.json").write_text(text)
            (folder/f"{name}.json").chmod(0o600)
        self.assertEqual(len(self.open()), 1)


class Deliver(Fixture):
    def test_one_line_with_the_path_and_the_whole_report_in_the_file(self):
        message, request = self.ask()
        n, report = request["number"], "Raport\x1b[31m\n"+"ż"*70000
        self.codex(event("task_started", "t1")+user(message))
        self.assertEqual((self.tick(), self.sent), ([], []))
        self.codex(event("task_complete", "t1", T0, last_agent_message=report))
        self.tick()
        (kind, repo, name, line), = self.sent
        self.assertEqual((kind, repo, name), ("claude", "/r/ha", "ha"))
        path = cr.folder(self.app.c)/f"{n}.md"
        self.assertTrue(line.startswith(cr.delivered_mark(n)+" Codex ha-ha-rev odpowiedział"))
        self.assertIn(str(path), line)
        self.assertNotIn("Raport", line)
        self.assertNotIn("\n", line)
        self.assertNotIn(cr.asked_mark(n), line)
        self.assertEqual(path.read_text(), report+"\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.open(), self.told), ([], []))
        self.tick()
        self.assertEqual(len(self.sent), 1)

    def answered(self):
        message, request = self.ask()
        self.codex(turn("t1", message, answer="Raport"))
        return request["number"]

    def test_the_owners_own_talk_never_arrives(self):
        message, request = self.ask()
        self.codex(event("task_started", "t1")+user(message)+event("turn_aborted", "t1")+turn("t2", "prywatne", answer="sekret"))
        self.tick()
        self.tick()
        self.assertEqual(len(self.sent), 1)                              # told once that it was interrupted
        self.assertIn("przerwana", self.sent[0][3])
        self.assertFalse(list(cr.folder(self.app.c).glob("*.md")))
        self.codex(turn("t3", "dokończ", answer="Raport "+cr.answer_mark(request["number"])))
        self.tick()
        self.assertIn("odpowiedział", self.sent[1][3])
        self.assertEqual(self.open(), [])

    def test_after_clear_or_in_a_new_session_nothing_is_typed(self):
        n = self.answered()
        self.talk["ha"] = OTHER                                          # /clear, or a new session under this name
        for _ in range(3):
            self.tick()
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.told), 1)
        self.assertIn(f"{n}.md", self.told[0])
        self.talk["ha"] = ASKED                                          # resumed: the conversation keeps its ID
        self.tick()
        self.assertEqual((len(self.sent), self.open()), (1, []))

    def test_an_unknown_conversation_waits(self):
        self.answered()
        self.talk = {}
        self.tick()
        self.assertEqual((self.sent, self.told, len(self.open())), ([], [], 1))

    def test_a_dialog_a_draft_and_the_typing_owner_wait_and_are_told_once(self):
        self.answered()
        for change in ({"status": "waiting"}, {"trouble": NotReady("x")}, {"typed": float("inf")}):
            old = {k: getattr(self, k) for k in change}
            for k, v in change.items():
                setattr(self, k, v)
            self.tick()
            for k, v in old.items():
                setattr(self, k, v)
        self.assertEqual((self.sent, self.told), ([], []))
        self.status = "waiting"
        for _ in range(12):
            self.tick()
        self.assertEqual(len(self.told), 1)
        self.status = "idle"
        self.tick()
        self.assertEqual((len(self.sent), self.open()), (1, []))

    def test_an_absent_session_gets_it_when_it_is_back(self):
        self.answered()
        ha = self.live.pop(0)
        self.tick()
        self.assertEqual(self.sent, [])
        self.live.append(ha)
        self.tick()
        self.assertEqual(len(self.sent), 1)

    def test_killed_after_the_paste_the_transcript_decides(self):
        def killed(text):
            self.transcript.write_text(json.dumps({"content": text})+"\n")
            raise KeyboardInterrupt
        self.answered()
        self.on_send = killed
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.on_send = None
        self.tick()
        self.assertEqual((self.sent, self.open()), ([], []))             # it had arrived: not typed again

    def test_killed_before_the_paste_it_is_sent(self):
        self.answered()
        self.on_send = mock.Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.on_send = None
        self.tick()
        self.assertEqual((len(self.sent), self.open()), (1, []))

    def test_pasted_but_not_submitted_waits_for_the_field(self):
        n = self.answered()
        self.trouble = Pasted("x")
        self.tick()
        self.assertEqual(len(self.open()), 1)
        self.trouble = NotReady("x")                                        # our own line is the draft now
        self.tick()
        self.assertEqual(len(self.open()), 1)
        self.transcript.write_text(cr.delivered_mark(n)+"\n")             # the owner pressed Enter
        self.tick()
        self.assertEqual((self.sent, self.open()), ([], []))

    def test_news_that_arrived_late_is_not_the_answer(self):
        for trouble in (Pasted("x"), KeyboardInterrupt()):
            message, request = self.ask()
            n = request["number"]
            self.codex(event("task_started", "t1")+user(message)+event("turn_aborted", "t1"))
            self.trouble = trouble
            with contextlib.suppress(KeyboardInterrupt):
                self.tick()                                              # "interrupted" is typed, its end unknown
            self.trouble = None
            self.transcript.write_text(cr.delivered_mark(n)+" … przerwana\n")     # the owner pressed Enter
            self.codex(turn("t2", "dokończ", answer="Raport "+cr.answer_mark(n)))
            self.tick()
            self.assertIn("odpowiedział", self.sent[-1][3])
            self.assertIn(n, self.sent[-1][3])
            self.assertEqual(self.open(), [])
        self.assertEqual(len(self.sent), 2)

    def test_two_askers_in_one_turn(self):
        first, a = self.ask()
        second, b = self.ask("A to?", {**ENV, "HUBI6_NAME": "drugi"})
        self.codex(event("task_started", "t1")+user(first)+user(second)+event("task_complete", "t1", T0, last_agent_message="Oba"))
        self.tick()
        self.assertEqual({(s[2], n in s[3]) for s, n in zip(sorted(self.sent, key=lambda s: s[2] != "ha"), (a["number"], b["number"]))},
                         {("ha", True), ("drugi", True)})
        self.assertEqual(self.open(), [])

    def test_a_message_that_never_reached_codex(self):
        self.ask()
        self.tick()
        self.assertEqual(self.sent, [])
        self.codex(event("task_started", "t1"))                          # it works: the message may still be queued
        self.tick(600)
        self.assertEqual(self.sent, [])
        self.codex(event("task_complete", "t1", T0, last_agent_message="co innego"))
        self.tick()
        self.assertIn("jeszcze nie przyjął", self.sent[0][3])
        self.tick()
        self.assertEqual((len(self.sent), len(self.open())), (1, 1))      # told once, still open

    def test_a_message_taken_in_late_still_gets_its_answer(self):
        message, _ = self.ask()
        self.tick(cr.UNSEEN+1)
        self.assertEqual(len(self.sent), 1)
        self.codex(turn("t1", message, answer="Raport"))                 # somebody pressed Enter in Codex's field
        self.tick()
        self.assertIn("odpowiedział", self.sent[1][3])
        self.assertEqual(self.open(), [])

    def test_a_turn_stopped_by_a_limit_is_no_rest(self):
        self.codex(event("task_started", "t1")+user("praca"))
        message, _ = self.ask()
        self.codex(event("task_complete", "t1", T0, "usage_limit_exceeded"))
        self.tick(cr.UNSEEN+1)
        self.assertEqual(self.sent, [])
        self.codex(turn("t2", TEXT["limit"], message, answer="Raport "+cr.answer_mark(self.open()[0])))
        self.tick()
        self.assertIn("odpowiedział", self.sent[0][3])

    def test_the_owner_wrote_in_the_same_turn(self):
        message, request = self.ask()
        self.codex(turn("t1", message, "prywatne", answer="sekret"))
        self.tick()
        self.tick()
        self.assertEqual((len(self.sent), len(self.open())), (1, 1))
        self.assertIn("nie przekazuję", self.sent[0][3])
        self.assertFalse(list(cr.folder(self.app.c).glob("*.md")))

    def test_the_owners_question_from_before_the_request_counts_too(self):
        self.codex(event("task_started", "t1")+user("prywatne"))
        message, request = self.ask()
        self.assertLess(request["offset"], self.rollout.stat().st_size)
        self.codex(user(message)+event("task_complete", "t1", T0, last_agent_message="sekret"))
        self.tick()
        self.assertIn("nie przekazuję", self.sent[0][3])

    def test_a_new_codex_conversation(self):
        _, request = self.ask()
        old, self.rollout = self.rollout, self.base/"nowa.jsonl"          # the first message, or /new in between
        self.rollout.write_text(turn("t1", cr.asked_mark(request["number"]), answer="Raport"))
        self.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertNotEqual(old, self.rollout)

    def test_one_broken_request_never_holds_up_the_others(self):
        self.answered()
        n = self.answered()
        real = cr.find

        def find(app, r, codex):
            if r["number"] != n:
                raise OSError("dysk")
            return real(app, r, codex)
        with mock.patch.object(cr, "find", find):
            said = self.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(any("dysk" in line for line in said))

    def test_old_requests_and_reports_go(self):
        self.ask()
        self.answered()
        self.tick()
        report, = cr.folder(self.app.c).glob("*.md")
        os.utime(report, (T0, T0))
        self.tick(cr.FORGET+1)
        self.assertEqual((self.open(), len(self.told)), ([], 1))
        self.assertTrue(report.exists())
        self.tick(cr.KEEP)
        self.assertFalse(report.exists())


if __name__ == "__main__":
    unittest.main()
