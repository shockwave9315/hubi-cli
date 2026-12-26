"""Codex goes on by itself after a usage limit: one message per stop, only once the limit is back."""
import contextlib
from dataclasses import replace
import io
import json
import logging
import os
from pathlib import Path
import symtable
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from hubi6 import cli, codex_resume as cr
from hubi6.config import Config
from hubi6.core.model import HubiError, State, Unavailable
from hubi6.services import NotReady

ROOT = Path(__file__).resolve().parent.parent
T0 = 1_800_000_000
OK = {"status": "ok", "five_left": "100", "five_reset": str(T0+18000), "week_left": "60", "week_reset": str(T0+90000), "allowed": "true"}
EMPTY = {**OK, "five_left": "0", "five_reset": str(T0+3600), "allowed": "false"}


def event(kind, turn, at=None, error=None, **more):
    payload = {"type": kind, "turn_id": turn, **more}
    if at is not None:
        payload["completed_at"] = at
    if error:
        payload["error"] = {"message": "You’ve hit your usage limit.", "codex_error_info": error}
    return json.dumps({"timestamp": "x", "type": "event_msg", "payload": payload})+"\n"


def stop(turn="t1", at=T0, error="usage_limit_exceeded"):
    return event("task_started", turn)+event("task_complete", turn, at, error)


class LastStop(unittest.TestCase):
    def read(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl") as f:
            f.write(text)
            f.flush()
            return cr.last_stop(f.name)

    def test_a_limit_stop(self):
        expected = {"turn": "t1", "kind": "limit", "at": T0}
        self.assertEqual(self.read(stop()), expected)
        noise = json.dumps({"type": "event_msg", "payload": {"type": "token_count"}})+"\n"+json.dumps(
            {"type": "response_item", "payload": {"text": '"task_started" w treści rozmowy'}})+"\n"
        self.assertEqual(self.read(stop()+noise+'{"type":"event_msg","payload":{"type":"task_sta'), expected)
        self.assertEqual(self.read(stop(error="server_overloaded"))["kind"], "capacity")

    def test_everything_else_is_not_ours(self):
        for text in ("", "śmieci\n", event("task_started", "t1"), event("task_complete", "t1", T0),
                     stop()+event("task_started", "t2"), event("turn_aborted", "t1"),
                     stop(error="unauthorized"), stop(error="cyber_policy"), event("task_complete", "t1", None, "usage_limit_exceeded")):
            self.assertIsNone(self.read(text), text)
        self.assertIsNone(cr.last_stop("/nie/ma"))

    def test_a_long_running_turn_is_running(self):
        self.assertIsNone(self.read(stop()+event("task_started", "t2")+(json.dumps({"type": "x", "p": "a"*1000})+"\n")*2200))


class Limits(unittest.TestCase):
    def test_back(self):
        self.assertTrue(cr.back(OK))
        self.assertTrue(cr.back({**OK, "five_left": "unknown"}))        # a plan without the 5 h window
        for bad in (EMPTY, {}, {**OK, "allowed": "unknown"}, {**OK, "five_left": "9"}, {**OK, "week_left": "1"},
                    {**OK, "five_left": "unknown", "week_left": "unknown"}, {"status": "error", "reason": "timeout"}):
            self.assertFalse(cr.back(bad), bad)

    def test_the_exhausted_window_says_when(self):
        self.assertEqual(cr.reset_at(EMPTY), T0+3600)
        self.assertEqual(cr.reset_at({**EMPTY, "week_left": "0"}), T0+90000)
        self.assertEqual(cr.reset_at(OK), 0)

    def test_same_probe_as_the_guard(self):
        self.assertEqual((ROOT/"hubi6/codex_limits.py").read_bytes(), (ROOT/"guard/limits.py").read_bytes())


class Tick(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.base, self.now, self.answer = base, T0+60, dict(EMPTY)
        self.sent, self.told, self.probes, self.keys, self.fail = [], [], 0, 0, None
        self.files = {}
        self.app = SimpleNamespace(c=SimpleNamespace(state_base=base, config_base=base, home=base), send=self.send,
                                   codex_file=lambda w: str(self.files[w.record.instance]),
                                   runtime_snapshot=lambda: SimpleNamespace(workloads=self.workloads))
        self.workloads = []
        self.codex("wykonawca", stop())
        cr.save(self.app.c, {"since": T0-1000})
        guard = mock.patch.object(cr, "guarded", lambda app, w: self.old_guard)
        self.old_guard = False
        guard.start()
        self.addCleanup(guard.stop)

    def codex(self, name, text, kind="codex", state=State.RUNNING):
        self.files[name] = self.base/f"{name}.jsonl"
        self.files[name].write_text(text)
        self.workloads.append(SimpleNamespace(state=state, session=SimpleNamespace(pid=1), record=SimpleNamespace(
            kind=kind, instance=name, repo=SimpleNamespace(path="/r/praca"))))

    def send(self, kind, repo, instance, text, ready):
        self.assertIs(ready, cr.input_empty)
        if self.fail:
            raise self.fail
        self.sent.append((kind, repo, instance, text))

    def limits(self):
        self.probes += 1
        return dict(self.answer)

    def tick(self, after=60):
        self.now += after
        return cr.tick(self.app, now=lambda: self.now, limits=self.limits, tell=self.told.append, typed=lambda w: self.keys)

    def test_waits_for_the_limit_and_sends_once(self):
        for _ in range(10):
            self.tick()
        self.assertEqual((self.sent, self.probes), ([], 2))              # every five minutes, not every minute
        self.assertEqual(cr.read_state(self.app.c)["waiting"][0]["name"], "praca/wykonawca")
        self.answer = OK
        self.tick(300)
        self.assertEqual(self.sent, [("codex", "/r/praca", "wykonawca", cr.TEXT["limit"])])
        self.files["wykonawca"].write_text(stop()+event("task_started", "t2"))
        self.tick(300)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(cr.read_state(self.app.c)["waiting"], [])

    def test_no_stopped_codex_no_probe(self):
        self.files["wykonawca"].write_text(event("task_started", "t1"))
        self.codex("master", stop(), kind="claude")
        self.codex("dawny", stop(), state=State.EXITED)
        self.tick()
        self.assertEqual((self.probes, self.sent), (0, []))

    def test_every_codex_is_watched(self):
        self.codex("rev", stop("t9"))
        self.answer = OK
        self.tick()
        self.assertEqual([s[2] for s in self.sent], ["wykonawca", "rev"])
        self.assertEqual(self.probes, 1)

    def test_older_stops_are_left_alone(self):
        cr.save(self.app.c, {"since": T0+1})
        self.answer = OK
        self.tick()
        self.assertEqual((self.sent, self.probes), ([], 0))

    def test_the_owner_was_faster(self):
        def limits():
            self.files["wykonawca"].write_text(stop()+event("task_started", "t2"))
            return OK
        cr.tick(self.app, now=lambda: self.now, limits=limits, tell=self.told.append, typed=lambda w: 0)
        self.assertEqual(self.sent, [])

    def test_never_into_the_owners_typing_nor_beside_the_old_guard(self):
        self.answer, self.keys = OK, self.now+50
        self.tick()
        self.keys, self.old_guard = 0, True
        self.tick()
        self.assertEqual(self.sent, [])
        self.old_guard = False
        self.tick()
        self.assertEqual(len(self.sent), 1)

    def test_nothing_typed_is_tried_again_a_doubtful_send_is_not(self):
        self.answer, self.fail = OK, Unavailable("Session is scrolled back (copy mode); retry shortly")
        self.tick()
        self.fail = HubiError("Message pasted but not submitted: the session was scrolled back")
        self.assertIn("nie powiodła się", self.tick()[0])
        self.fail = None
        self.tick()
        self.assertEqual((self.sent, self.told), ([], []))
        self.tick(300)
        self.tick()
        self.assertEqual(len(self.told), 1)                              # the owner hears about it, once
        self.assertIn("nie ruszył", self.told[0])

    def test_a_scrolled_back_pane_only_delays(self):
        self.answer, self.fail = OK, Unavailable("Session is scrolled back (copy mode); retry shortly")
        self.tick()
        self.tick()
        self.assertEqual(cr.read_state(self.app.c)["sent"], {})
        self.fail = None
        for _ in range(6):
            self.tick()
        self.assertEqual((len(self.sent)), 1)

    def test_a_draft_or_dialog_is_told_once_and_waits(self):
        self.answer, self.fail = OK, NotReady("x")
        for _ in range(4):
            self.tick()
        self.assertEqual((self.sent, len(self.told)), ([], 1))
        self.assertTrue(cr.read_state(self.app.c)["waiting"][0]["blocked"])
        self.fail = None
        self.tick()
        self.assertEqual(len(self.sent), 1)

    def test_one_broken_send_does_not_stop_the_others(self):
        self.codex("rev", stop("t9"))
        self.answer, good = OK, self.app.send

        def send(kind, repo, instance, text, ready):
            if instance == "wykonawca":
                raise OSError("tmux")
            good(kind, repo, instance, text, ready)
        self.app.send = send
        self.tick()
        self.tick()
        self.assertEqual([s[2] for s in self.sent], ["rev"])

    def test_a_codex_without_a_known_file_does_not_stop_the_others(self):
        self.codex("rev", stop("t9"))
        self.answer = OK
        self.app.codex_file = lambda w: None if w.record.instance == "wykonawca" else str(self.files["rev"])
        self.tick()
        self.assertEqual([s[2] for s in self.sent], ["rev"])

    def test_repeated_stops_slow_down(self):
        self.answer = OK
        for n in range(1, 7):
            self.files["wykonawca"].write_text(stop(f"t{n}", self.now))
            self.tick()
        self.assertEqual((len(self.sent), len(self.told)), (3, 1))
        self.tick(cr.SLOW)
        self.assertEqual(len(self.sent), 4)

    def test_capacity_waits_five_minutes_and_needs_no_probe(self):
        self.files["wykonawca"].write_text(stop(error="server_overloaded"))
        self.tick()
        self.assertEqual(self.sent, [])
        self.tick(300)
        self.assertEqual((self.sent[0][3], self.probes), (cr.TEXT["capacity"], 0))

    def test_two_ticks_never_overlap(self):
        self.answer = OK
        with cr.only_one(self.app.c) as mine:
            self.assertTrue(mine)
            self.tick()
        self.assertEqual(self.sent, [])

    def test_the_push_shares_the_refusal_note_with_the_sessions(self):
        with mock.patch.object(cr.notify, "load", return_value="ustawienia") as load, mock.patch.object(cr.notify, "send") as send:
            cr.push(self.app.c, "x")
        load.assert_called_once_with(self.base, self.base)
        send.assert_called_once_with("ustawienia", "Hubi: Codex", "x")

    def test_summary(self):
        self.assertIsNone(cr.summary(self.app.c))
        timer = cr.units(self.app.c)[1]
        timer.parent.mkdir(parents=True)
        timer.touch()
        self.tick()
        style, text = cr.summary(self.app.c, now=lambda: self.now)
        self.assertEqual(style, "warn")
        self.assertRegex(text, r"^praca/wykonawca stoi na limicie, ruszy sam ok\. \d\d\.\d\d \d\d:\d\d")
        self.files["wykonawca"].write_text(event("task_started", "t2"))
        self.tick()
        self.assertEqual(cr.summary(self.app.c)[0], "ok")


E = "\x1b"
HINT = f"{E}[1m›{E}[0m{E}[38;5;252m{E}[48;5;235m {E}[2mAsk Codex to do anything{E}[0m{E}[48;5;235m"
FOOTER = f"{E}[39m{E}[49m  {E}[38;5;221mGPT-6.3-Astra high{E}[38;5;244m · ~/repos/ha{E}[39m"


class Command(unittest.TestCase):
    """`hubi codex-resume …` as the timer runs it, through main(): the steps alone were tested, the command was broken."""
    def run_main(self, *argv):
        logger = logging.getLogger("hubi6")
        self.addCleanup(setattr, logger, "handlers", list(logger.handlers))      # main() adds a file handler
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        for name in ("state", "config", "run", "cache"):
            (base/name).mkdir(mode=0o700)
        with mock.patch.dict(os.environ, {"HOME": tmp.name, "XDG_CONFIG_HOME": tmp.name}):
            c = Config.load()
        c = replace(c, home=base, repos=base/"repos", state_base=base/"state", config_base=base/"config",
                    runtime_base=base/"run", cache_base=base/"cache")
        out, err, app = io.StringIO(), io.StringIO(), SimpleNamespace(c=c)
        with mock.patch("hubi6.services.App", lambda config: app), mock.patch("hubi6.cli.Config.load", lambda path=None: c), \
                mock.patch.object(cr, "tick", lambda a: ["krok pierwszy"]), \
                mock.patch("hubi6.codex_reply.tick", lambda a: ["krok drugi"]), \
                mock.patch.object(cr, "switch", lambda a, on: out.write(f"switch {on}\n")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["codex-resume", *argv])
        self.assertEqual(code, 0, err.getvalue())
        return out.getvalue()

    def test_every_action(self):
        self.assertEqual(self.run_main("tick"), "krok pierwszy\nkrok drugi\n")
        self.assertIn("Wznawianie Codexa po limicie: wyłączone", self.run_main("status"))
        self.assertIn("switch True", self.run_main("on"))
        self.assertIn("switch False", self.run_main("off"))

    def test_no_local_name_hides_a_command(self):
        """It happened with guard and with codex_resume: an import in one branch of execute() broke another."""
        top = symtable.symtable(Path(cli.__file__).read_text(), "cli.py", "exec")
        functions = [t for t in top.get_children() if t.get_type() == "function"]
        commands = {t.get_name() for t in functions}
        for t in functions:
            self.assertEqual(commands & (set(t.get_locals())-set(t.get_parameters())), set(), t.get_name())


class InputEmpty(unittest.TestCase):
    """Screens as tmux captured them from Codex 0.178, and Codex's own dialog snapshots."""
    def empty(self, *lines, x=2, y=None):
        y = max((n for n, line in enumerate(lines) if "›" in line), default=0) if y is None else y
        return cr.input_empty("\n".join(lines)+"\n", x, y)

    def test_codex_0_180(self):
        """Lines of a real Codex 0.180, run with empty settings."""
        rule = f"{E}[38;5;244m"+"─"*150
        below = [rule, f"{E}[39m  {E}[38;5;223mtrial default{E}[39m · {E}[38;5;151m/repo{E}[39m", f"  {E}[1m←{E}[0m for agents · {E}[1m?{E}[0m for shortcuts"]
        self.assertTrue(self.empty("", rule, f"{E}[1m{E}[39m›{E}[0m {E}[2mAsk Codex to do anything{E}[0m", *below))
        self.assertFalse(self.empty("", rule, f"{E}[1m{E}[39m›{E}[0m zaczęty tekst", *below, x=15))

    def test_an_empty_field(self):
        self.assertTrue(self.empty(f"{E}[1m› {E}[0mzrób CP5", "", "■ You’ve hit your usage limit.", "", HINT, "", FOOTER))
        self.assertTrue(self.empty("", f"{E}[1m›{E}[0m ", "", FOOTER))

    def test_the_frame_codex_draws_around_the_field(self):
        rule = f"{E}[38;5;244m"+"─"*60
        field = f"{E}[1m{E}[39m›{E}[0m {E}[2mAsk Codex to do anything{E}[0m"
        self.assertTrue(self.empty("• Working (4m 02s)", "", rule, field, rule, FOOTER))
        self.assertFalse(self.empty(rule, f"{E}[1m›{E}[0m szkic", rule, FOOTER))
        self.assertFalse(self.empty(rule, field, "─ Wybierz", FOOTER))

    def test_a_draft(self):
        self.assertFalse(self.empty("", f"{E}[1m›{E}[0m usuń katalog", "", FOOTER, x=14))
        self.assertFalse(self.empty("", f"{E}[1m›{E}[0m usuń katalog", "", FOOTER))          # the cursor moved back
        self.assertFalse(self.empty("", f"{E}[1m›{E}[0m ", "  druga linia szkicu", "", FOOTER, x=13, y=2))

    def test_a_dialog(self):
        for mark in ("› 1. Switch to gpt-6-luna", f"{E}[1;36m› 1. Switch to gpt-6-luna{E}[0m"):
            self.assertFalse(self.empty("  Approaching rate limits", "", mark, "  2. Keep current model", "", "  enter select · esc back"))

    def test_history_or_an_unknown_screen(self):
        self.assertFalse(self.empty("/ T R A N S C R I P T /", HINT, "", "• Odpowiedź Codexa"))   # ^t: more text at the edge below
        self.assertFalse(self.empty(f"{E}[2m›{E}[0m ", "", FOOTER))                              # the field is switched off
        for screen in ("", "$ ", "dev@host:~$ codex", "›"):
            self.assertFalse(self.empty(screen, x=0), screen)

    def test_a_colour_is_not_a_style(self):
        self.assertFalse(self.empty(f"{E}[1m›{E}[0m {E}[38;5;2mszkic{E}[0m", FOOTER))
        self.assertFalse(self.empty(f"{E}[1m›{E}[0m {E}[38;2;2;2;2mszkic{E}[0m", FOOTER))


class Guarded(unittest.TestCase):
    def test_unknown_means_do_not_write(self):
        for status, expected in ((SimpleNamespace(configured=True, running=False, unit="unknown"), True),
                                 (SimpleNamespace(configured=True, running=True, unit="active"), True),
                                 (SimpleNamespace(configured=True, running=False, unit="inactive"), False),
                                 (SimpleNamespace(configured=False, running=False, unit="unknown"), False)):
            with mock.patch("hubi6.guard.Guard", lambda app: SimpleNamespace(status=lambda log_lines: status)):
                self.assertIs(cr.guarded(None, None), expected)
        with mock.patch("hubi6.guard.Guard", mock.Mock(side_effect=HubiError("x"))):
            self.assertTrue(cr.guarded(None, None))


class Switch(unittest.TestCase):
    def test_on_keeps_its_start_and_off_removes_the_units(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cr, "guarded", lambda app, w: False), \
                mock.patch.object(cr.shutil, "which", lambda name, path=None: f"/bin/{name}"):
            base = Path(tmp)
            app, calls = SimpleNamespace(c=SimpleNamespace(state_base=base, home=base)), []

            def run(argv, check):
                calls.append(argv[2:])
            cr.switch(app, True, run=run, env={"PATH": "/x"}, now=lambda: 5)
            cr.switch(app, True, run=run, env={"PATH": "/x"}, now=lambda: 9)
            self.assertEqual(cr.read_state(app.c)["since"], 5)
            service, timer = cr.units(app.c)
            self.assertIn("ExecStart=/bin/hubi6 codex-resume tick", service.read_text())
            self.assertIn(["enable", "--now", "hubi6-codex-resume.timer"], calls)
            cr.switch(app, False, run=run)
            self.assertFalse(service.exists() or timer.exists())

    def test_refused_while_the_old_guard_runs(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cr, "guarded", lambda app, w: True), \
                mock.patch.object(cr.shutil, "which", lambda name, path=None: f"/bin/{name}"):
            app = SimpleNamespace(c=SimpleNamespace(state_base=Path(tmp), home=Path(tmp)))
            with self.assertRaisesRegex(HubiError, "old guard"):
                cr.switch(app, True, run=None, env={"PATH": "/x"})


if __name__ == "__main__":
    unittest.main()
