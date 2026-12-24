"""ntfy: a session's question reaches the owner's phone. A local HTTP server stands in for ntfy."""
import email.header
import http.server
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

from hubi6 import notify, role_hook

ENV = {"HUBI6_NAME": "master", "HUBI6_REPO": "/r/praca", "HUBI6_TYPE": "claude", "HUBI6_PID": "42"}
ASK = {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion", "tool_input": {"questions": [{"question": "Scalać?"}]}}


class Server:
    """Answers every POST with the given status, body and headers; keeps what it got."""
    def __init__(self, status=200, body=b'{"id":"x1"}', headers=()):
        got = self.got = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                got.append((self.path, dict(self.headers), self.rfile.read(int(self.headers["Content-Length"])).decode()))
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                got.append(("GET", {}, {}))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"id":"login page"}')

            def log_message(self, *args):
                pass
        self.http = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/"

    def __enter__(self):
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def __exit__(self, *args):
        self.http.shutdown()
        self.http.server_close()


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def setup_file(self, text='url = "https://ntfy.example"\ntopic = "alarmy"\ntoken = "none"\n'):
        (self.dir/"ntfy.toml").write_text(text)


class Load(Case):
    def test_absent_good_and_wrong(self):
        self.assertIsNone(notify.load(self.dir))
        self.setup_file()
        s = notify.load(self.dir)
        self.assertEqual((s.url, s.topic, s.token), ("https://ntfy.example/", "alarmy", ""))
        for bad in ('url = "ftp://x"\ntopic = "a"', 'url = "https://x"', 'url = "https://x"\ntopic = "a/b"',
                    'url = "https://u:p@x"\ntopic = "a"', 'url = "https://x"\ntopic = "a"\ntoken = "t"', "zepsute"):
            self.setup_file(bad)
            with self.assertRaises(notify.NotifyError, msg=bad):
                notify.load(self.dir)

    def test_token_is_private_and_only_over_https(self):
        self.setup_file()
        secret = self.dir/"ntfy.token"
        self.setup_file('url = "https://ntfy.example"\ntopic = "alarmy"\n')
        with self.assertRaisesRegex(notify.NotifyError, "brak tokenu"):       # never an unauthorised try
            notify.load(self.dir)
        secret.write_text("tk_abc\n")
        secret.chmod(0o644)
        with self.assertRaisesRegex(notify.NotifyError, "0600") as caught:
            notify.load(self.dir)
        self.assertNotIn("tk_abc", str(caught.exception))
        secret.chmod(0o600)
        self.assertEqual(notify.load(self.dir).token, "tk_abc")
        for bad, words in ((b"\xff\xfe", "odczytać"), (b"  \n", "pusty")):
            secret.write_bytes(bad)
            with self.assertRaisesRegex(notify.NotifyError, words):
                notify.load(self.dir)
        secret.write_text("tk_abc")
        self.setup_file('url = "http://ntfy.example"\ntopic = "a"')
        with self.assertRaisesRegex(notify.NotifyError, "https"):
            notify.load(self.dir)


class Send(unittest.TestCase):
    def test_delivers_polish_text_and_token(self):
        with Server() as server:
            notify.send(notify.Settings(server.url, "alarmy", "tk"), "praca-żółw pyta", "Czy scalać\ngałąź?\x1b[0m "+"ż"*900)
        path, headers, body = server.got[0]
        title = str(email.header.make_header(email.header.decode_header(headers["Title"])))
        self.assertEqual((path, headers["Authorization"], title), ("/alarmy", "Bearer tk", "praca-żółw pyta"))
        self.assertTrue(body.startswith("Czy scalać gałąź? [0m żżż"))
        self.assertEqual(len(body), notify.TEXT_LIMIT)

    def test_a_login_redirect_is_not_a_delivery(self):
        with Server(302, b"", [("Location", "/login")]) as server:
            with self.assertRaisesRegex(notify.NotifyError, "Cloudflare Access"):
                notify.send(notify.Settings(server.url, "a"), "t", "x")
        self.assertEqual(len(server.got), 1)                 # never followed

    def test_refusals_and_odd_answers(self):
        for status, body, words in ((401, b"", "token"), (403, b"", "tematu"), (404, b"", "tokenu"), (500, b"", "500"),
                                    (200, b"<html>", "brak połączenia"), (200, b"{}", "nie potwierdziło")):
            with Server(status, body) as server, self.assertRaisesRegex(notify.NotifyError, words):
                notify.send(notify.Settings(server.url, "a", "sekret"), "t", "x")

    def test_a_refusal_silences_everyone_until_the_settings_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for code in (401, 403, 404):
                with Server(code, b"") as server:
                    (base/"ntfy.toml").write_text(f'url = "{server.url}"\ntopic = "a"\ntoken = "none"\n')
                    os.utime(base/"ntfy.toml", (time.time()-10,)*2)
                    for _ in range(3):
                        with self.assertRaises(notify.NotifyError):
                            notify.send(notify.load(base, base), "t", "x")
                    self.assertEqual(len(server.got), 1, code)
                    os.utime(base/"ntfy.toml", (time.time()+1,)*2)            # the owner corrected something
                    with self.assertRaises(notify.NotifyError):
                        notify.send(notify.load(base, base), "t", "x")
                    self.assertEqual(len(server.got), 2, code)
                (base/"ntfy-refused").unlink()
            with Server() as server:                                          # after an hour, or without a refusal
                (base/"ntfy.toml").write_text(f'url = "{server.url}"\ntopic = "a"\ntoken = "none"\n')
                (base/"ntfy-refused").touch()
                os.utime(base/"ntfy.toml", (time.time()-9000,)*2)
                os.utime(base/"ntfy-refused", (time.time()-notify.REFUSED_SEC-1,)*2)
                notify.send(notify.load(base, base), "t", "x")
                self.assertEqual(len(server.got), 1)

    def test_a_busy_server_is_no_refusal(self):
        with tempfile.TemporaryDirectory() as tmp, Server(500, b"") as server:
            (Path(tmp)/"ntfy.toml").write_text(f'url = "{server.url}"\ntopic = "a"\ntoken = "none"\n')
            for _ in range(2):
                with self.assertRaises(notify.NotifyError):
                    notify.send(notify.load(tmp, tmp), "t", "x")
            self.assertEqual(len(server.got), 2)

    def test_the_push_opens_the_conversation(self):
        with tempfile.TemporaryDirectory() as tmp, Server() as server:
            (Path(tmp)/"sessions").mkdir()
            env, note = {"CLAUDE_CONFIG_DIR": tmp, "HUBI6_PID": "7"}, Path(tmp)/"sessions/7.json"
            self.assertIsNone(notify.conversation_link(env))
            for bridge, link in ((None, None), ("session_01Ab", "https://claude.ai/code/session_01Ab"), ("x\r\nHost: zły", None), (5, None)):
                note.write_text(json.dumps({"bridgeSessionId": bridge}))
                self.assertEqual(notify.conversation_link(env), link)
            note.write_text(json.dumps({"bridgeSessionId": "session_01Ab"}))
            self.assertIsNone(notify.conversation_link(env, copy=True))     # a copy is another conversation
            self.assertIsNone(notify.conversation_link({}))
            notify.send(notify.Settings(server.url, "a"), "t", "x", click=notify.conversation_link(env))
            notify.send(notify.Settings(server.url, "a"), "t", "x")
            self.assertEqual([got[1].get("Click") for got in server.got], ["https://claude.ai/code/session_01Ab", None])

    def test_unreachable(self):
        with Server() as server:
            url = server.url
        with self.assertRaisesRegex(notify.NotifyError, "brak połączenia"):
            notify.send(notify.Settings(url, "a"), "t", "x")


class Present(unittest.TestCase):
    def tmux(self, out):
        def run(argv, **kw):
            self.assertIn("-N", argv)
            return SimpleNamespace(stdout=out)
        return run

    def test_only_a_fresh_key_in_this_session_counts(self):
        for out, expected in (("41 100\n42 1980\n", True), ("41 1999\n42 1950\n", False), ("41 1999\n", False), ("", False), ("śmieci", False)):
            self.assertIs(notify.owner_present(ENV, now=2000, run=self.tmux(out)), expected, out)
        self.assertFalse(notify.owner_present({}, now=2000, run=self.tmux("42 1999\n")))

        def missing(*a, **k):
            raise FileNotFoundError("tmux")
        self.assertFalse(notify.owner_present(ENV, run=missing))


class Unanswered(unittest.TestCase):
    """The owner gives a task and puts the phone away; or stays and answers."""
    def wait(self, keys, closes_at=None):
        """keys: when they type; closes_at: when the dialog is answered. Returns (push?, seconds waited)."""
        now = [1000.0]

        def sleep(seconds):
            now[0] += seconds
        pushed = notify.unanswered(ENV, typed=lambda env: max((k for k in keys if k <= now[0]), default=0),
                                   is_open=lambda env: closes_at is None or now[0] < closes_at, clock=lambda: now[0], sleep=sleep)
        return pushed, now[0]-1000

    def test_nobody_there_is_told_at_once(self):
        self.assertEqual(self.wait([]), (True, 0))
        self.assertEqual(self.wait([900]), (True, 0))

    def test_put_away_after_typing_is_still_told(self):
        pushed, waited = self.wait([990])
        self.assertTrue(pushed)
        self.assertTrue(50 <= waited <= 55, waited)
        pushed, waited = self.wait([990, 1030])              # one more key, then away
        self.assertTrue(pushed)
        self.assertTrue(90 <= waited <= 95, waited)

    def test_an_answer_ends_it_quietly(self):
        self.assertFalse(self.wait([995, 1012], closes_at=1012)[0])

    def test_endless_typing_ends_before_claudes_timeout(self):
        pushed, waited = self.wait(range(1000, 3000))
        self.assertTrue(pushed)
        self.assertTrue(waited < 900-notify.TIMEOUT, waited)

    def test_status_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**ENV, "CLAUDE_CONFIG_DIR": tmp}
            self.assertTrue(notify.still_open(env))
            Path(tmp, "sessions").mkdir()
            for status, expected in (("waiting", True), ("busy", False), ("idle", False)):
                Path(tmp, "sessions/42.json").write_text(json.dumps({"status": status}))
                self.assertIs(notify.still_open(env), expected)


class Copy(Case):
    def proc(self, *rows):
        for pid, name, parent in rows:
            (self.dir/str(pid)).mkdir()
            (self.dir/str(pid)/"stat").write_text(f"{pid} ({name}) S {parent} 1 1")
        return notify.is_copy(ENV, self.dir, rows[0][0])

    def test_the_original(self):
        self.assertFalse(self.proc((90, "python3", 80), (80, "sh", 42), (42, "claude", 5), (5, "tmux: server", 1)))

    def test_a_fork_under_the_original(self):
        self.assertTrue(self.proc((90, "python3", 80), (80, "sh", 70), (70, "claude", 60), (60, "supervisor", 42), (42, "claude", 5)))

    def test_unknown_is_the_original(self):
        self.assertFalse(self.proc((90, "python3", 80)))


PERMISSION = {"hook_event_name": "Notification", "notification_type": "permission_prompt", "message": "Claude needs your permission"}


class Hook(Case):
    def call(self, event, env=ENV, wait=True, deliver=None, copy=False):
        sent = []
        code = notify.hook(["--config", str(self.dir), "--state", str(self.dir)],
                           io.StringIO(event if isinstance(event, str) else json.dumps(event)), env,
                           deliver=deliver or (lambda s, title, text, click: sent.append((title, text))), wait=lambda env: wait, copy=lambda env: copy)
        self.assertEqual(code, 0)
        return sent

    def ask(self, text):
        return {**ASK, "tool_input": {"questions": [{"question": text}]}}

    def broken(self, *args, **more):
        raise notify.NotifyError("sieć")

    def test_both_events_of_one_dialog_give_one_push(self):
        self.setup_file()
        self.assertEqual(self.call(ASK), [("praca-master pyta", "Scalać?")])
        self.assertEqual(self.call(PERMISSION), [])
        self.assertEqual(self.call(PERMISSION, env={**ENV, "HUBI6_NAME": "rev"}), [("praca-rev pyta", "Claude czeka na Twoją zgodę")])

    def test_two_questions_in_a_row_both_go(self):
        self.setup_file()
        self.assertEqual(len(self.call(self.ask("A?"))+self.call(self.ask("B?"))), 2)
        self.assertEqual(self.call(self.ask("B?")), [])

    def test_two_permissions_in_a_row_both_go(self):
        self.setup_file()
        self.assertEqual(len(self.call(PERMISSION)+self.call(PERMISSION)), 2)

    def test_a_question_right_after_a_permission_goes(self):
        self.setup_file()
        self.assertEqual([t for _, t in self.call(PERMISSION)+self.call(ASK)], ["Claude czeka na Twoją zgodę", "Scalać?"])

    def test_the_second_event_retries_a_failed_first(self):
        self.setup_file()
        self.assertEqual(self.call(ASK, deliver=self.broken), [])
        self.assertEqual(len(self.call(PERMISSION)), 1)

    def test_a_later_permission_is_a_new_matter(self):
        self.setup_file()
        self.call(ASK)
        mark = next(self.dir.glob("ntfy-*"))
        data = json.loads(mark.read_text())
        mark.write_text(json.dumps({**data, "asked": data["asked"]-notify.PAIR_SEC-1}))
        self.assertEqual(len(self.call(PERMISSION)), 1)

    def test_a_copy_says_so_and_ignores_the_originals_window(self):
        self.setup_file()
        self.assertEqual(self.call(ASK, wait=False, copy=True), [("kopia praca-master pyta", "Scalać?")])

    def test_quiet_cases(self):
        self.assertEqual(self.call(ASK), [])                 # not set up
        self.setup_file()
        self.assertEqual(self.call(ASK, wait=False), [])
        for event in ({**ASK, "agent_id": "a"}, {**ASK, "tool_name": "Bash"}, "zepsute", "[]",
                      {"hook_event_name": "Notification", "notification_type": "idle_prompt", "message": "x"}):
            self.assertEqual(self.call(event), [], event)
        self.assertEqual(self.call(ASK, env={**ENV, "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}), [])

    def test_names(self):
        self.assertEqual(notify.who({**ENV, "HUBI6_TYPE": "codex"}), "codex praca-master")
        self.assertEqual(notify.who({**ENV, "HUBI6_REPO": os.path.expanduser("~")}), "home-master")
        self.assertEqual(notify.who({}), "Hubi")


class Rule(Case):
    def test_sessions_hear_about_it_only_when_it_is_set_up(self):
        text = role_hook.build({"source": "startup"}, {**ENV, "HOME": "/h"}, self.dir/"roles", True)
        self.assertNotIn("hubi notify", text)
        self.setup_file()
        text = role_hook.build({"source": "startup"}, {**ENV, "HOME": "/h"}, self.dir/"roles", True)
        self.assertIn("hubi notify -m", text)


if __name__ == "__main__":
    unittest.main()
