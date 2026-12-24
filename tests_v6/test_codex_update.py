"""Codex updates on stand-ins for npm and codex: never the real installation.

The stand-ins keep a little registry in a temp directory: the newest published
version, the installed one, versions whose install fails, versions that refuse
Hubi's flags and versions whose binary lost check_for_update_on_startup."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

from hubi6 import codex_update as cu
from hubi6.core.model import HubiError

NPM = r'''#!/usr/bin/python3
import os, sys
from pathlib import Path
reg = Path(os.environ["FAKE_REG"])
def get(name, default=""):
    p = reg/name
    return p.read_text().split() if p.exists() else default
a = sys.argv[1:]
if a[:2] == ["view", "@openai/codex"]:
    print(get("latest")[0]); sys.exit(0)
if a[:2] == ["root", "-g"]:
    print(reg/"root"); sys.exit(0)
if a[:2] == ["install", "-g"]:
    version = a[2].split("@")[-1]
    (reg/"installs").open("a").write(version+"\n")
    if version in get("fail_install", []):
        (reg/"installed").unlink(missing_ok=True)      # an interrupted install leaves nothing
        print("npm ERR! network", file=sys.stderr); sys.exit(1)
    (reg/"installed").write_text(version)
    binary = reg/"root/@openai/codex/vendor/bin/codex"
    binary.parent.mkdir(parents=True, exist_ok=True)
    key = b"" if version in get("nokey", []) else b"check_for_update_on_startup"
    binary.write_bytes(b"\0"*1_100_000+key)
    sys.exit(0)
sys.exit(2)
'''
CODEX = r'''#!/usr/bin/python3
import os, sys
from pathlib import Path
reg = Path(os.environ["FAKE_REG"])
p = reg/"installed"
if not p.exists():
    sys.exit(127)
version = p.read_text().strip()
if "--version" in sys.argv:
    print("codex-cli "+version); sys.exit(0)
if "--help" in sys.argv:
    bad = (reg/"bad").read_text().split() if (reg/"bad").exists() else []
    if version in bad:
        print("error: unexpected argument '--no-daemon'", file=sys.stderr); sys.exit(2)
    print("usage"); sys.exit(0)
sys.exit(0)
'''


class Fake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.reg = root/"reg"
        self.reg.mkdir()
        bin_ = root/"bin"
        bin_.mkdir()
        for name, text in (("npm", NPM), ("codex", CODEX)):
            (bin_/name).write_text(text)
            (bin_/name).chmod(0o755)
        self.c = SimpleNamespace(state_base=root/"state", home=root,
                                 agents={"codex": ["codex", "--no-daemon", "-c", "check_for_update_on_startup=false"]})
        self.env = {"PATH": f"{bin_}:/usr/bin:/bin", "FAKE_REG": str(self.reg)}
        self.running = []
        self.clock = [1_800_000_000.0]
        self.set(installed="0.178.0", latest="0.180.0")
        # the installed version's binary
        binary = self.reg/"root/@openai/codex/vendor/bin/codex"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"\0"*1_100_000+b"check_for_update_on_startup")

    def tearDown(self):
        self.tmp.cleanup()

    def set(self, **files):
        for name, value in files.items():
            (self.reg/name).write_text(value)

    def updater(self):
        return cu.Updater(self.c, processes=lambda: list(self.running), now=lambda: self.clock[0], env=self.env)

    def installs(self):
        p = self.reg/"installs"
        return p.read_text().split() if p.exists() else []

    def installed(self):
        p = self.reg/"installed"
        return p.read_text().strip() if p.exists() else None


class Update(Fake):
    def test_updates_and_checks_when_no_codex_runs(self):
        s = self.updater().update()
        self.assertEqual(s["result"], "updated")
        self.assertEqual((s["from"], s["to"]), ("0.178.0", "0.180.0"))
        self.assertEqual(self.installed(), "0.180.0")
        style, text = cu.summary(cu.read_state(self.c), now=self.clock[0])
        self.assertEqual(style, "ok")
        self.assertIn("0.178.0 → 0.180.0", text)
        self.assertIn("hubi codex-update back", text)

    def test_never_installs_while_any_codex_runs(self):
        self.running = [4242]
        s = self.updater().update()
        self.assertEqual(s["result"], "waiting")
        self.assertEqual(self.installs(), [])
        self.assertIn("czeka na zamknięcie Codexa", cu.summary(s)[1])

    def test_a_codex_that_starts_between_the_checks_still_stops_the_install(self):
        calls = []
        def processes():
            calls.append(1)
            return [] if len(calls) == 1 else [99]          # appears after the first check
        u = cu.Updater(self.c, processes=processes, now=lambda: self.clock[0], env=self.env)
        self.assertEqual(u.update()["result"], "waiting")
        self.assertEqual(self.installs(), [])

    def test_current_version_does_nothing(self):
        self.set(latest="0.178.0")
        self.assertEqual(self.updater().update()["result"], "current")
        self.assertEqual(self.installs(), [])
        self.assertIsNone(cu.summary(cu.read_state(self.c)))

    def test_interrupted_install_goes_back_and_skips_that_version(self):
        self.set(fail_install="0.180.0")
        s = self.updater().update()
        self.assertEqual(s["result"], "rolled_back")
        self.assertEqual(self.installed(), "0.178.0")
        self.assertEqual(s["skipped"], ["0.180.0"])
        self.assertIn("pominięta: 0.180.0", cu.summary(s)[1])

    def test_version_refusing_hubis_flags_goes_back(self):
        self.set(bad="0.180.0")
        s = self.updater().update()
        self.assertEqual(s["result"], "rolled_back")
        self.assertIn("refused Hubi's flags", s["detail"])
        self.assertEqual(self.installed(), "0.178.0")

    def test_version_without_the_update_prompt_key_goes_back(self):
        self.set(nokey="0.180.0")
        s = self.updater().update()
        self.assertEqual(s["result"], "rolled_back")
        self.assertIn("check_for_update_on_startup", s["detail"])
        self.assertEqual(self.installed(), "0.178.0")

    def test_failed_way_back_says_codex_is_broken_and_how_to_repair(self):
        self.set(bad="0.180.0", fail_install="0.178.0")
        s = self.updater().update()
        self.assertEqual(s["result"], "broken")
        style, text = cu.summary(s)
        self.assertEqual(style, "bad")
        self.assertIn("NIE DZIAŁAĆ", text)
        self.assertIn("npm install -g @openai/codex@0.178.0", text)

    def test_second_night_after_a_rejection_installs_nothing(self):
        self.set(bad="0.180.0")
        self.updater().update()
        before = self.installs()
        s = self.updater().update()
        self.assertEqual(s["result"], "skipped")
        self.assertEqual(self.installs(), before)
        self.set(latest="0.181.0")                          # a newer one is tried again
        self.assertEqual(self.updater().update()["result"], "updated")
        self.assertEqual(self.installed(), "0.181.0")

    def test_back_returns_and_skips_the_version_that_came(self):
        self.updater().update()
        s = self.updater().back()
        self.assertEqual(s["result"], "rolled_back")
        self.assertEqual(self.installed(), "0.178.0")
        self.assertIn("0.180.0", s["skipped"])
        self.assertEqual(self.updater().update()["result"], "skipped")

    def test_back_refuses_while_codex_runs_and_without_history(self):
        with self.assertRaisesRegex(HubiError, "No earlier"):
            self.updater().back()
        self.updater().update()
        self.running = [1]
        with self.assertRaisesRegex(HubiError, "Codex is running"):
            self.updater().back()

    def test_npm_failure_is_recorded_for_the_menu(self):
        os.unlink(self.reg/"latest")
        s = self.updater().update()
        self.assertEqual(s["result"], "failed")
        self.assertEqual(cu.summary(s)[0], "warn")

    def test_old_update_notice_disappears_after_a_week(self):
        self.updater().update()
        self.assertIsNone(cu.summary(cu.read_state(self.c), now=self.clock[0]+8*86400))


class Lock(Fake):
    def test_start_waits_for_an_update_and_an_update_waits_for_a_start(self):
        with cu.locked(self.c, exclusive=True, wait=1):
            with self.assertRaisesRegex(HubiError, "Codex update in progress"):
                with cu.start_lock(self.c, wait=.3):
                    pass
        with cu.start_lock(self.c, wait=1):
            s = self.updater().update(wait=.3)
            self.assertEqual(s["result"], "waiting")
            self.assertEqual(self.installs(), [])

    def test_a_start_proceeds_as_soon_as_the_update_ends(self):
        started = []
        def start():
            with cu.start_lock(self.c, wait=5):
                started.append(time.monotonic())
        with cu.locked(self.c, exclusive=True, wait=1):
            t = threading.Thread(target=start)
            t.start()
            time.sleep(.5)
            self.assertEqual(started, [])
            released = time.monotonic()
        t.join(5)
        self.assertEqual(len(started), 1)
        self.assertGreaterEqual(started[0], released)


class Processes(unittest.TestCase):
    def test_finds_the_native_binary_and_the_node_launcher_only_for_this_user(self):
        with tempfile.TemporaryDirectory() as t:
            proc = Path(t)
            def fake(pid, comm, *argv):
                d = proc/str(pid)
                d.mkdir()
                (d/"comm").write_text(comm+"\n")
                (d/"cmdline").write_bytes(b"\0".join(a.encode() for a in argv)+b"\0")
            fake(10, "codex", "/x/vendor/bin/codex", "--no-daemon")
            fake(11, "node", "node", "/home/u/.npm-global/bin/codex", "resume")
            fake(12, "bash", "bash", "-c", "echo codex")
            fake(13, "python3", "python3", "/home/u/codex_notes.py")
            (proc/"self").mkdir()
            self.assertEqual(cu.codex_processes(proc=proc, me=-1), [10, 11])


class Timer(unittest.TestCase):
    def test_units_carry_the_owners_path_and_the_polish_clock(self):
        service, timer = cu.unit_texts("/home/u/.local/bin/hubi6", "/home/u/.npm-global/bin:/usr/bin", Path("/home/u"))
        self.assertIn("Environment=PATH=/home/u/.npm-global/bin:/usr/bin", service)
        self.assertIn("ExecStart=/home/u/.local/bin/hubi6 codex-update auto", service)
        self.assertIn("OnCalendar=*-*-* 04:00:00 Europe/Warsaw", timer)

    def test_timer_on_writes_units_and_enables_off_removes(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            bin_ = home/"bin"
            bin_.mkdir()
            for name in ("hubi6", "npm", "node", "codex"):
                (bin_/name).write_text("#!/bin/sh\n")
                (bin_/name).chmod(0o755)
            calls = []
            c = SimpleNamespace(home=home)
            cu.timer(c, True, run=lambda argv, **kw: calls.append(argv), env={"PATH": str(bin_)})
            units = home/".config/systemd/user"
            self.assertTrue((units/"hubi6-codex-update.timer").exists())
            self.assertIn(["systemctl", "--user", "enable", "--now", "hubi6-codex-update.timer"], calls)
            cu.timer(c, False, run=lambda argv, **kw: calls.append(argv), env={"PATH": str(bin_)})
            self.assertFalse((units/"hubi6-codex-update.timer").exists())
            self.assertFalse((units/"hubi6-codex-update.service").exists())

    def test_timer_refuses_without_npm(self):
        with tempfile.TemporaryDirectory() as t:
            bin_ = Path(t)
            (bin_/"hubi6").write_text("#!/bin/sh\n")
            (bin_/"hubi6").chmod(0o755)
            with self.assertRaisesRegex(HubiError, "Program unavailable: npm"):
                cu.timer(SimpleNamespace(home=bin_), True, run=lambda *a, **k: None, env={"PATH": str(bin_)})


if __name__ == "__main__":
    unittest.main()
