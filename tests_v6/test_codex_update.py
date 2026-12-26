"""Codex updates on stand-ins for npm and codex: never the real installation.

The stand-ins keep a little registry in a temp directory: the newest published
version, the installed one, versions whose install fails, versions that refuse
Hubi's flags and versions whose binary lost check_for_update_on_startup."""
import json
import os
import subprocess
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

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
    def test_a_host_without_time_zones_still_updates_at_night(self):
        from hubi6.codex_update import due
        noon = 1798286400                              # 26.12.2026 12:00 UTC
        with mock.patch("zoneinfo.ZoneInfo", side_effect=KeyError("Europe/Warsaw")):
            self.assertTrue(due({"checked": noon-86400}, noon))
            self.assertFalse(due({"checked": noon-3600}, noon))

    def test_updates_and_checks_when_no_codex_runs(self):
        s = self.updater().update()
        self.assertEqual(s["result"], "updated")
        self.assertEqual((s["last_update"]["from"], s["last_update"]["to"]), ("0.178.0", "0.180.0"))
        self.assertNotIn("installing", s)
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
        self.assertIn("czeka: Codex działa", cu.summary(s)[1])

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
        self.assertIn("pominięte: 0.180.0", cu.summary(s)[1])

    def test_version_refusing_hubis_flags_goes_back(self):
        self.set(bad="0.180.0")
        s = self.updater().update()
        self.assertEqual(s["result"], "rolled_back")
        self.assertIn("odrzuca flagi Hubi", s["detail"])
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

    # ---- review #20

    def hanging(self, versions):
        """run() whose npm install of these versions times out (after removing the old one, as a cut-off npm may)."""
        def run(argv, **kw):
            if "install" in argv and argv[-1].split("@")[-1] in versions:
                (self.reg/"installed").unlink(missing_ok=True)
                raise subprocess.TimeoutExpired(argv, kw.get("timeout", 0))
            return subprocess.run(argv, **kw)
        return cu.Updater(self.c, run=run, processes=lambda: list(self.running), now=lambda: self.clock[0], env=self.env)

    def test_npm_timeout_goes_back_never_failed(self):
        s = self.hanging({"0.180.0"}).update()
        self.assertEqual(s["result"], "rolled_back")
        self.assertIn("15 min", s["detail"])
        self.assertEqual(s["skipped"], ["0.180.0"])
        self.assertEqual(self.installed(), "0.178.0")

    def test_timeout_on_the_way_back_is_broken_with_a_repair(self):
        self.set(bad="0.180.0")
        s = self.hanging({"0.178.0"}).update()
        self.assertEqual(s["result"], "broken")
        self.assertEqual(s["repair"], "npm install -g @openai/codex@0.178.0")
        self.assertEqual(s["skipped"], ["0.180.0"])

    def test_a_check_that_raises_counts_as_a_failed_check(self):
        u = self.updater()
        calls = []
        def key_present():
            calls.append(1)
            if len(calls) == 1:
                raise PermissionError(13, "Permission denied")
            return True
        u.key_present = key_present
        s = u.update()
        self.assertEqual(s["result"], "rolled_back")
        self.assertIn("sprawdzenie nie powiodło się", s["detail"])

    def test_install_cut_off_from_outside_is_undone_by_the_next_run(self):
        cu.write_state(self.c, {"result": "installing", "detail": "0.178.0 → 0.180.0",
                                "installing": {"from": "0.178.0", "to": "0.180.0", "at": self.clock[0]}})
        (self.reg/"installed").unlink()                     # the host went down mid-npm
        self.assertIn("przerwana", cu.summary(cu.read_state(self.c))[1])
        s = self.updater().update()
        self.assertEqual(s["result"], "rolled_back")
        self.assertIn("instalacja przerwana", s["detail"])
        self.assertEqual(self.installed(), "0.178.0")
        self.assertNotIn("installing", s)

    def test_install_cut_off_after_npm_finished_is_kept(self):
        cu.write_state(self.c, {"result": "installing", "installing": {"from": "0.178.0", "to": "0.180.0", "at": 1}})
        self.set(installed="0.180.0")
        s = self.updater().update()
        self.assertEqual(s["result"], "updated")
        self.assertEqual(s["last_update"]["to"], "0.180.0")
        self.assertEqual(self.installs(), [])

    def test_cut_off_install_waits_while_codex_runs(self):
        cu.write_state(self.c, {"result": "installing", "installing": {"from": "0.178.0", "to": "0.180.0", "at": 1}})
        self.running = [7]
        s = self.updater().update()
        self.assertEqual(s["result"], "installing")
        self.assertEqual(self.installs(), [])

    def test_update_notice_lasts_a_week_through_quiet_nights(self):
        self.updater().update()
        self.clock[0] += 86400
        self.assertEqual(self.updater().update()["result"], "current")
        self.assertIn("0.178.0 → 0.180.0", cu.summary(cu.read_state(self.c), now=self.clock[0])[1])

    def test_back_refuses_after_a_version_installed_by_hand(self):
        self.updater().update()
        self.set(installed="0.181.0")
        with self.assertRaisesRegex(HubiError, "is not the last update 0.180.0"):
            self.updater().back()
        self.assertEqual(self.installed(), "0.181.0")
        self.assertNotIn("0.180.0", cu.read_state(self.c).get("skipped", []))

    def test_texts_for_the_owner_are_polish(self):
        self.set(bad="0.180.0")
        texts = [cu.summary(self.updater().update())[1]]
        self.set(latest="0.181.0")
        self.updater().update()
        texts.append(cu.summary(self.updater().back())[1])
        texts.append(cu.summary(cu.read_state(self.c))[1])
        for text in texts:
            for english in ("rejected", "back to", "returned by hand", "refused Hubi", "reports", "failed:", "waits"):   # codex's own stderr may stay English
                self.assertNotIn(english, text)

    def test_unchecked_key_is_said(self):
        u = self.updater()
        u.key_present = lambda: None
        s = u.update()
        self.assertEqual(s["result"], "updated")
        self.assertFalse(s["last_update"]["key_checked"])
        self.assertIn("nie sprawdzono", cu.summary(s, now=self.clock[0])[1])
        checked = {**s, "last_update": {**s["last_update"], "key_checked": True}}
        self.assertNotIn("nie sprawdzono", cu.summary(checked, now=self.clock[0])[1])

    # ---- review #20, round 3

    def test_broken_stays_until_repaired_and_next_run_repairs_it(self):
        self.set(bad="0.180.0")
        s = self.hanging({"0.178.0"}).update()                 # bad flags, then the way back times out
        self.assertEqual(s["result"], "broken")
        self.assertIsNone(self.installed())
        self.running = [5]                                     # night 2 with a Codex process: still broken
        s = self.updater().update()
        self.assertEqual((s["result"], s["repair"]), ("broken", "npm install -g @openai/codex@0.178.0"))
        self.assertEqual(cu.summary(s)[0], "bad")
        self.running = []
        with cu.start_lock(self.c, wait=1):                     # a start holds the lock: still broken
            self.assertEqual(self.updater().update(wait=.2)["result"], "broken")
        s = self.updater().update()                            # night 3: repaired
        self.assertEqual(s["result"], "rolled_back")
        self.assertEqual(self.installed(), "0.178.0")
        self.assertNotIn("broken", s)
        self.assertNotIn("repair", s)
        self.assertEqual(self.updater().update()["result"], "skipped")

    def test_broken_repaired_by_hand_is_cleared(self):
        self.set(bad="0.180.0")
        self.hanging({"0.178.0"}).update()
        self.set(installed="0.178.0")                          # the owner ran the repair command
        before = self.installs()
        s = self.updater().update()
        self.assertEqual(s["result"], "rolled_back")
        self.assertIn("ręcznie", s["detail"])
        self.assertEqual(self.installs(), before)

    def test_back_cut_off_before_npm_finished_completes_the_return(self):
        self.updater().update()                                # 0.178 -> 0.180
        u = self.hanging({"0.178.0"})                          # back's npm is cut off, nothing installed
        real_save = u.save
        def save(state, **changes):
            out = real_save(state, **changes)
            if out.get("result") == "installing":
                raise RuntimeError("killed")                  # the process dies right after saving "installing"
            return out
        u.save = save
        with self.assertRaisesRegex(RuntimeError, "killed"):
            u.back()
        s = cu.read_state(self.c)
        self.assertEqual(s["installing"]["action"], "back")
        self.assertIn("0.180.0", s["skipped"])                 # rejected before npm ran
        (self.reg/"installed").unlink(missing_ok=True)
        s = self.updater().update()                            # next night finishes the return
        self.assertEqual(s["result"], "rolled_back")
        self.assertEqual(self.installed(), "0.178.0")
        self.assertNotIn("0.178.0", s["skipped"])
        self.assertEqual(self.updater().update()["result"], "skipped")   # and 0.180 stays out

    def test_back_cut_off_after_npm_finished_stays_back(self):
        self.updater().update()
        cu.write_state(self.c, {**cu.read_state(self.c), "result": "installing", "skipped": ["0.180.0"],
                                "installing": {"action": "back", "from": "0.180.0", "to": "0.178.0", "at": 1}})
        self.set(installed="0.178.0")
        s = self.updater().update()
        self.assertEqual(s["result"], "rolled_back")
        self.assertEqual(s["skipped"], ["0.180.0"])
        self.assertIsNone(s.get("last_update"))
        self.assertEqual(self.updater().update()["result"], "skipped")

    def test_cut_off_install_survives_a_busy_lock(self):
        cu.write_state(self.c, {"result": "installing", "installing": {"action": "update", "from": "0.178.0", "to": "0.180.0", "at": 1}})
        (self.reg/"installed").unlink()
        with cu.start_lock(self.c, wait=1):
            s = self.updater().update(wait=.2)
        self.assertEqual(s["installing"]["from"], "0.178.0")
        self.assertEqual(s["result"], "installing")
        s = self.updater().update()                            # next night: back to 0.178, not "updated ? -> 0.180"
        self.assertEqual(s["result"], "rolled_back")
        self.assertEqual(self.installed(), "0.178.0")

    def test_back_refuses_while_an_update_is_unfinished(self):
        self.updater().update()
        cu.write_state(self.c, {**cu.read_state(self.c), "installing": {"action": "update", "from": "a", "to": "b", "at": 1}})
        with self.assertRaisesRegex(HubiError, "unfinished"):
            self.updater().back()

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

    def test_a_waiting_start_says_so_once(self):
        notes = []
        with cu.locked(self.c, exclusive=True, wait=1):
            self.assertTrue(cu.installing(self.c))
            with self.assertRaises(HubiError):
                with cu.start_lock(self.c, wait=.5, on_wait=lambda: notes.append(cu.WAIT_NOTICE)):
                    pass
        self.assertEqual(notes, [cu.WAIT_NOTICE])
        self.assertFalse(cu.installing(self.c))
        with cu.start_lock(self.c, wait=1, on_wait=lambda: notes.append("x")):
            pass
        self.assertEqual(len(notes), 1)                      # a free lock says nothing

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
    def test_waiting_night_is_not_a_failed_unit(self):
        self.assertIn("SuccessExitStatus=3", cu.unit_texts("/x/hubi6", "/p", "/h")[0])

    def test_units_carry_the_owners_path_and_the_polish_clock(self):
        service, timer = cu.unit_texts("/home/u/.local/bin/hubi6", "/home/u/.npm-global/bin:/usr/bin", Path("/home/u"))
        self.assertIn("Environment=PATH=/home/u/.npm-global/bin:/usr/bin", service)
        self.assertIn("ExecStart=/home/u/.local/bin/hubi6 codex-update auto", service)
        self.assertIn("OnCalendar=*:0/10", timer)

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
            self.assertIn(["systemctl", "--user", "restart", "hubi6-codex-update.timer"], calls)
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
