"""ntfy: a session's question reaches the owner's phone. A local HTTP server stands in for ntfy."""
import http.server
import io
import json
import os
from pathlib import Path
import tempfile
import threading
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
                got.append((self.path, dict(self.headers), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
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

    def setup_file(self, text='url = "https://ntfy.example"\ntopic = "alarmy"\n'):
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
        secret.write_text("tk_abc\n")
        secret.chmod(0o644)
        with self.assertRaisesRegex(notify.NotifyError, "0600") as caught:
            notify.load(self.dir)
        self.assertNotIn("tk_abc", str(caught.exception))
        secret.chmod(0o600)
        self.assertEqual(notify.load(self.dir).token, "tk_abc")
        self.setup_file('url = "http://ntfy.example"\ntopic = "a"')
        with self.assertRaisesRegex(notify.NotifyError, "https"):
            notify.load(self.dir)


class Send(unittest.TestCase):
    def test_delivers_polish_text_and_token(self):
        with Server() as server:
            notify.send(notify.Settings(server.url, "alarmy", "tk"), "praca-master pyta", "Czy scalać\ngałąź?\x1b[0m "+"ż"*900)
        path, headers, body = server.got[0]
        self.assertEqual((path, headers["Authorization"], body["topic"], body["title"]), ("/", "Bearer tk", "alarmy", "praca-master pyta"))
        self.assertTrue(body["message"].startswith("Czy scalać gałąź? [0m żżż"))
        self.assertEqual(len(body["message"]), notify.TEXT_LIMIT)

    def test_a_login_redirect_is_not_a_delivery(self):
        with Server(302, b"", [("Location", "/login")]) as server:
            with self.assertRaisesRegex(notify.NotifyError, "Cloudflare Access"):
                notify.send(notify.Settings(server.url, "a"), "t", "x")
        self.assertEqual(len(server.got), 1)                 # never followed

    def test_refusals_and_odd_answers(self):
        for status, body, words in ((401, b"", "token"), (403, b"", "tematu"), (500, b"", "500"),
                                    (200, b"<html>", "brak połączenia"), (200, b"{}", "nie potwierdziło")):
            with Server(status, body) as server, self.assertRaisesRegex(notify.NotifyError, words):
                notify.send(notify.Settings(server.url, "a", "sekret"), "t", "x")

    def test_unreachable(self):
        with Server() as server:
            url = server.url
        with self.assertRaisesRegex(notify.NotifyError, "brak połączenia"):
            notify.send(notify.Settings(url, "a"), "t", "x")


class Present(unittest.TestCase):
    def tmux(self, activity):
        def run(argv, **kw):
            self.assertIn("-N", argv)
            return SimpleNamespace(stdout="41 inna\n42 moja sesja\n" if "list-panes" in argv else
                                   (activity if argv[argv.index("-t")+1] == "=moja sesja" else "9999999999\n"))
        return run

    def test_only_a_fresh_key_in_this_session_counts(self):
        for activity, expected in (("1000\n1950\n", True), ("1000\n", False), ("", False), ("śmieci", False)):
            self.assertIs(notify.owner_present(ENV, now=2000, run=self.tmux(activity)), expected, activity)
        self.assertFalse(notify.owner_present({**ENV, "HUBI6_PID": "7"}, now=2000, run=self.tmux("1999")))
        self.assertFalse(notify.owner_present({}, now=2000, run=self.tmux("1999")))

        def missing(*a, **k):
            raise FileNotFoundError("tmux")
        self.assertFalse(notify.owner_present(ENV, run=missing))


class Hook(Case):
    def call(self, event, env=ENV, present=False, deliver=None):
        sent = []
        code = notify.hook(["--config", str(self.dir), "--state", str(self.dir)],
                           io.StringIO(event if isinstance(event, str) else json.dumps(event)), env,
                           deliver=deliver or (lambda s, title, text: sent.append((title, text))), present=lambda env: present)
        self.assertEqual(code, 0)
        return sent

    def fresh(self):
        for p in self.dir.glob("ntfy-*"):
            p.unlink()

    def test_a_dialog_is_pushed_once(self):
        self.setup_file()
        self.assertEqual(self.call(ASK), [("praca-master pyta", "Scalać?")])
        permission = {"hook_event_name": "Notification", "notification_type": "permission_prompt", "message": "Zgoda?"}
        self.assertEqual(self.call(permission), [])          # the second event of the same dialog
        self.assertEqual(self.call(permission, env={**ENV, "HUBI6_NAME": "rev"}), [("praca-rev pyta", "Zgoda?")])
        self.fresh()
        self.assertEqual(self.call(permission), [("praca-master pyta", "Zgoda?")])

    def test_quiet_cases(self):
        self.assertEqual(self.call(ASK), [])                 # not set up
        self.setup_file()
        self.assertEqual(self.call(ASK, present=True), [])
        for event in ({**ASK, "agent_id": "a"}, {**ASK, "tool_name": "Bash"}, "zepsute", "[]",
                      {"hook_event_name": "Notification", "notification_type": "idle_prompt", "message": "x"}):
            self.assertEqual(self.call(event), [], event)
        self.assertEqual(self.call(ASK, env={**ENV, "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}), [])

        def broken(*args):
            raise notify.NotifyError("sieć")
        self.assertEqual(self.call(ASK, deliver=broken), [])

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
