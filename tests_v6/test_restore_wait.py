"""Waiting for services after a host restart: the file, the probe on a real local server, the wait itself."""
import contextlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from hubi6 import autostart, cli, restore_wait
from hubi6.core.model import HubiError, State
from tests_v6.support import LAB, bootstrap, repo

ROOT = Path(__file__).resolve().parent.parent
URL = "http://192.168.1.10:8123/api/mcp"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.c = SimpleNamespace(config_base=base/"config", state_base=base/"state", home=base/"home",
                                 prepare=lambda: (base/"state").mkdir(exist_ok=True))
        self.c.config_base.mkdir()

    def write(self, text):
        restore_wait.path(self.c).write_text(text)


class File(Base):
    def load(self):
        s = restore_wait.load(self.c)
        return s.urls, s.limit, s.settle

    def test_no_file_and_an_empty_list_mean_no_waiting(self):
        self.assertEqual(self.load(), ([], 180, 30))
        self.write("wait_for = []\n")
        self.assertEqual(self.load(), ([], 180, 30))

    def test_addresses_and_limit(self):
        self.write(f'wait_for = ["{URL}"]\nlimit = 60\nsettle = 5\n')
        self.assertEqual(self.load(), ([URL], 60, 5))

    def test_wrong_files_are_refused(self):
        for text in ("wait_for = 1", 'wait_for = "http://a/"', "wait_for = [1]", 'wait_for = ["ftp://a/"]', 'wait_for = ["a:8123"]',
                     'wait_for = ["http://user:haslo@a/"]', 'wait_for = ["http://a/?token=x"]', 'wait_for = ["http://a:port/"]',
                     'wait_for = ["http://a/ b"]', "inne = 1", f'wait_for = ["{URL}"]\nlimit = 0', f'wait_for = ["{URL}"]\nlimit = true', f'wait_for = ["{URL}"]\nsettle = -1', "nie toml"):
            self.write(text)
            with self.assertRaises(HubiError, msg=text) as e:
                restore_wait.load(self.c)
            self.assertNotIn("haslo", str(e.exception))


class Served(unittest.TestCase):
    def serve(self, *codes, on_request=lambda: None):
        seen, codes = [], list(codes)
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(dict(self.headers))
                on_request()
                code = codes.pop(0) if len(codes) > 1 else codes[0]
                self.send_response(code)
                if code == 302:
                    self.send_header("Location", "/gdzie-indziej")
                self.end_headers()
            def log_message(self, *args):
                pass
        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/api/mcp", seen


class Probe(Served):
    def test_which_answers_mean_ready(self):
        for code, expected in ((404, False), (500, False), (503, False), (200, True), (302, True), (405, True),
                               (401, restore_wait.REFUSED), (403, restore_wait.REFUSED)):
            url, seen = self.serve(code)
            self.assertEqual(restore_wait.ready(url), expected, code)
            self.assertEqual(len(seen), 1, code)                      # a redirect is not followed
            self.assertNotIn("Authorization", seen[0])

    def test_nobody_listens_or_it_is_not_http(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.assertFalse(restore_wait.ready(f"http://127.0.0.1:{s.getsockname()[1]}/"))
        with socket.create_server(("127.0.0.1", 0)) as s:
            def garbage():
                peer, _ = s.accept()
                with peer:
                    peer.recv(1000)
                    peer.sendall(b"to nie jest http\r\n\r\n")
            threading.Thread(target=garbage, daemon=True).start()
            self.assertFalse(restore_wait.ready(f"http://127.0.0.1:{s.getsockname()[1]}/"))

    def test_a_silent_service_does_not_hang_the_probe(self):
        with socket.create_server(("127.0.0.1", 0)) as s, mock.patch.object(restore_wait, "PROBE_TIMEOUT", .1):
            self.assertFalse(restore_wait.ready(f"http://127.0.0.1:{s.getsockname()[1]}/"))

    def test_a_proxy_from_the_environment_is_not_asked(self):
        url, _ = self.serve(405)
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9", "no_proxy": ""}):
            self.assertTrue(restore_wait.ready(url))


class Wait(Base):
    def run_wait(self, answers, limit=180, up=86400):
        """answers(address, seconds since the start) says whether it is ready."""
        self.time, self.said = 0.0, []
        def sleep(s):
            self.time += s
        return restore_wait.wait(self.c, restore_wait.Settings([URL, "http://b/"], limit), probe=lambda u: answers(u, self.time),
                                 sleep=sleep, clock=lambda: self.time, say=self.said.append, up=lambda: up+self.time)

    def test_ready_at_once_does_not_wait_or_speak(self):
        self.assertEqual(self.run_wait(lambda u, t: True), [])
        self.assertEqual((self.time, self.said), (0, []))
        self.assertFalse(restore_wait.note(self.c).exists())

    def test_ready_at_once_on_a_host_that_has_just_started_still_settles(self):
        self.assertEqual(self.run_wait(lambda u, t: True, up=5), [])
        self.assertTrue(restore_wait.SETTLE <= self.time <= restore_wait.SETTLE+restore_wait.PAUSE, self.time)
        self.assertIn("host dopiero wstał", self.said[0])

    def test_an_address_that_refuses_is_asked_once(self):
        asked = []
        def answers(u, t):
            asked.append(u)
            return restore_wait.REFUSED if u == URL else t >= 10
        self.assertEqual(self.run_wait(answers), [])
        self.assertEqual(asked.count(URL), 1)
        self.assertGreater(asked.count("http://b/"), 10)
        self.assertGreaterEqual(self.time, 10+restore_wait.SETTLE)

    def test_a_good_restore_clears_the_note_of_a_bad_one(self):
        self.run_wait(lambda u, t: False)
        self.assertIsNotNone(restore_wait.summary(self.c))
        self.run_wait(lambda u, t: True)
        self.assertIsNone(restore_wait.summary(self.c))

    def test_uptime_is_read_from_the_system(self):
        self.assertGreater(restore_wait.uptime(), 0)

    def test_ready_after_a_while_gets_time_to_settle(self):
        self.assertEqual(self.run_wait(lambda u, t: u == "http://b/" or t >= 28), [])
        self.assertTrue(28+restore_wait.SETTLE <= self.time <= 28+restore_wait.SETTLE+2*restore_wait.PAUSE, self.time)
        self.assertIn("192.168.1.10:8123", self.said[0])
        self.assertIsNone(restore_wait.summary(self.c))

    def test_a_service_that_goes_away_again_starts_the_count_anew(self):
        self.run_wait(lambda u, t: 10 <= t < 20 or t >= 40)
        self.assertGreaterEqual(self.time, 40+restore_wait.SETTLE)

    def test_never_ready_ends_at_the_limit_and_says_which(self):
        self.assertEqual(self.run_wait(lambda u, t: u == "http://b/"), [URL])
        self.assertTrue(180 <= self.time <= 182, self.time)
        self.assertIn("UWAGA: 192.168.1.10:8123", self.said[-1])
        style, text = restore_wait.summary(self.c)
        self.assertEqual(style, "warn")
        self.assertIn("/mcp", text)
        import time
        self.assertIsNone(restore_wait.summary(self.c, now=time.time()+restore_wait.SHOW_LATE_FOR+1))

    def test_the_menu_says_what_is_waited_for_and_forgets_a_wait_cut_short(self):
        restore_wait.remember(self.c, {"waiting": "a:1", "until": 1000})
        self.assertIn("na a:1, najwyżej do 01:16;", restore_wait.summary(self.c, now=960)[1])   # 1000 s after 1970, Polish time
        self.assertIsNone(restore_wait.summary(self.c, now=1031))
        for damaged in ("[]", "{}", '{"waiting": "a", "until": "x"}', "nie json"):
            restore_wait.note(self.c).write_text(damaged)
            self.assertIsNone(restore_wait.summary(self.c), damaged)

    def test_an_unwritable_state_folder_does_not_stop_the_restore(self):
        self.c.prepare = mock.Mock(side_effect=OSError(28, "No space left on device"))
        self.assertEqual(self.run_wait(lambda u, t: t >= 4), [])


class Command(Base):
    def status(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(autostart, "enabled", lambda c: True):
            code = cli.restore(SimpleNamespace(c=self.c), SimpleNamespace(action="status"))
        return code, out.getvalue(), err.getvalue()

    def test_status_tells_what_claude_waits_for(self):
        self.assertNotIn("poczekają", self.status()[1])
        self.write(f'wait_for = ["{URL}"]\n')
        code, out, _ = self.status()
        self.assertEqual(code, 0)
        self.assertIn("Sesje Claude poczekają na 192.168.1.10:8123, najwyżej 180 s", out)

    def test_status_fails_on_a_wrong_file(self):
        self.write("wait_for = 1\n")
        code, _, err = self.status()
        self.assertEqual(code, 1)
        self.assertIn("restore.toml", err)


@unittest.skipUnless(LAB, "sessions in tmux only under the disposable UID")
class RealCommand(Served):
    """`hubi6 restore now` as the unit runs it: real processes, tmux and scopes, a local server in place of Home Assistant."""
    def test_after_a_host_restart_codex_comes_back_at_once_and_claude_after_the_service(self):
        from tests_v6.test_runtime import wait_for
        app = bootstrap()
        path = repo("restore-wait")
        config, self.order = app.c.config_base/"restore.toml", []
        self.addCleanup(lambda: config.unlink(missing_ok=True))
        self.addCleanup(lambda: [app.stop(w.record.id) for w in app.runtime_snapshot().workloads if w.record.repo.path == str(path)])

        def running():
            return {w.record.kind: w.record.id for w in app.runtime_snapshot().workloads
                    if w.record.repo.path == str(path) and w.state == State.RUNNING}
        def hubi(*words):
            return subprocess.run([sys.executable, "-m", "hubi6", *words], cwd=ROOT, capture_output=True, text=True, timeout=120)
        def report_status(stop):                                             # like Claude Code; without it Hubi looks for 30 s
            sessions = Path.home()/".claude/sessions"
            sessions.mkdir(parents=True, exist_ok=True)
            while not stop.wait(.5):
                try:
                    workloads = app.runtime_snapshot().workloads
                except HubiError:                                           # the server is being replaced
                    continue
                for w in workloads:
                    if w.record.kind == "claude" and w.record.repo.path == str(path) and w.session:
                        file = sessions/f"{w.session.pid}.json"
                        if not file.exists():
                            file.write_text(json.dumps({"pid": w.session.pid, "cwd": str(path), "status": "idle"}))
                            self.addCleanup(file.unlink, missing_ok=True)
        stop = threading.Event()
        reporter = threading.Thread(target=report_status, args=(stop,))
        reporter.start()
        self.addCleanup(reporter.join)
        self.addCleanup(stop.set)

        def host_restart():                                                  # every scope and the tmux server are gone
            old = app.snapshot().server_pid
            for w in app.runtime_snapshot().workloads:
                subprocess.run(["systemctl", "--user", "stop", w.record.scope], check=False)
            app.tmux.command("kill-server")
            wait_for(lambda: app.snapshot().runtime_health == "OK" and app.snapshot().server_pid != old)
            self.assertEqual(running(), {})
        autostart.path(app.c).unlink(missing_ok=True)
        first = {kind: app.start(kind, str(path), "czeka").id for kind in ("claude", "codex")}
        host_restart()
        url, asked = self.serve(404, 404, 405, on_request=lambda: self.order.append(set(running())))
        config.write_text(f'wait_for = ["{url}"]\nlimit = 60\nsettle = 3\n')
        self.assertIn("Sesje Claude poczekają na 127.0.0.1", hubi("restore", "status").stdout)
        done = hubi("restore", "now")
        self.assertEqual(done.returncode, 0, done.stdout+done.stderr)
        self.assertEqual(set(running()), {"claude", "codex"}, done.stdout)
        self.assertFalse(set(running().values()) & set(first.values()))
        self.assertTrue(all(kinds == {"codex"} for kinds in self.order), self.order)     # Codex at once, Claude not before the answer
        self.assertGreaterEqual(len(asked), 4)
        text = done.stdout
        self.assertLess(text.index("wznowiono codex"), text.index("czekam na 127.0.0.1"))
        self.assertLess(text.index("usługi odpowiadają"), text.index("wznowiono claude"))
        self.assertIn("wznowiono: 2, błędy: 0", text)
        self.assertIn("wznowiono: 0, błędy: 0", hubi("restore", "now").stdout)       # nothing is missing: no wait, no copy

        config.write_text("to nie jest toml")
        self.assertEqual(hubi("restore", "status").returncode, 1)
        host_restart()
        done = hubi("restore", "now")
        self.assertEqual(done.returncode, 0, done.stdout+done.stderr)
        self.assertIn("nie czekam na żadną usługę", done.stdout)
        self.assertEqual(set(running()), {"claude", "codex"})


if __name__ == "__main__":
    unittest.main()
