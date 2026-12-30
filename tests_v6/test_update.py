"""`hubi update` and the menu's word about a newer version. The installation itself: test_upgrade, in the lab."""
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from hubi6 import cli, update
from hubi6.config import Config
from hubi6.core.model import HubiError
from hubi6.storage import atomic_json
from tools import upgrade_v6

# A stand-in for the new version's tool: it writes down how it was called.
TOOL = """import os, sys
from pathlib import Path
Path(os.environ["SEEN"]).write_text(" ".join(sys.argv[1:])+"|"+os.environ.get("HUBI_UPDATE", "")+"|"+os.getcwd())
sys.exit(3)
"""


class Update(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.c = replace(Config.load(), home=self.root, cache_base=self.root/"cache")
        self.github = self.root/"github"
        (self.github/"tools").mkdir(parents=True)
        self.sh("init", "-q", "-b", "main")
        self.first = self.commit("one")
        self.second = self.commit("two")
        self.seen = self.root/"seen"
        env = patch.dict(os.environ, SEEN=str(self.seen))
        env.start()
        self.addCleanup(env.stop)

    def sh(self, *argv):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *argv],
                              cwd=self.github, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, text):
        (self.github/"tools/upgrade_v6.py").write_text(TOOL+"# "+text)
        self.sh("add", "-A")
        self.sh("commit", "-qm", text)
        return self.sh("rev-parse", "HEAD")

    def install(self, revision):
        lib = self.root/".local/lib/hubi6"
        lib.mkdir(parents=True, exist_ok=True)
        (lib/"REVISION").write_text(revision+"\n")

    def run_update(self, **options):
        code = update.run(self.c, url=str(self.github), **options)
        return code, self.seen.read_text().split("|")

    def test_the_menu_speaks_only_when_github_has_another_version(self):
        self.assertIsNone(update.summary(self.c))                    # not installed, never asked
        self.install(self.first)
        self.assertIsNone(update.summary(self.c))
        update.check(self.c, str(self.github))
        self.assertEqual(update.noted(self.c)["head"], self.second)
        self.assertIn("nowsza wersja", update.summary(self.c)[1])
        self.install(self.second)                                    # updated meanwhile: the old answer says nothing
        self.assertIsNone(update.summary(self.c))
        update.check(self.c, str(self.github))
        self.assertIsNone(update.summary(self.c))

    def test_no_network_or_a_damaged_note_is_silence(self):
        self.install(self.first)
        update.check(self.c, str(self.root/"nowhere"))
        self.assertIsNone(update.noted(self.c))
        update.check(self.c, str(self.github))
        for data in ([], {}, {"time": time.time(), "head": "x", "installed": self.first}, {"time": "x", "head": self.second, "installed": self.first},
                     {"time": time.time()+9999, "head": self.second, "installed": self.first}):
            atomic_json(self.c.cache_base/"update.json", data)
            self.assertIsNone(update.summary(self.c), data)

    def test_the_new_versions_own_tool_does_the_work(self):
        self.install(self.first)
        code, (words, marked, where) = self.run_update()
        self.assertEqual((code, words, marked), (3, "", "1"))        # its exit code comes back unchanged
        self.assertEqual(where, str(self.c.cache_base/"upgrade/source"))
        self.assertEqual(self.run_update(now=True)[1][0], "--now")
        third = self.commit("three")                                 # an older copy is replaced
        self.run_update()
        self.assertTrue((Path(where)/"tools/upgrade_v6.py").read_text().endswith("three"))
        self.assertEqual(update.noted(self.c)["head"], third)
        self.assertEqual([p.name for p in (self.c.cache_base/"upgrade").iterdir()], ["source"])

    def test_a_version_that_is_not_on_github_is_never_replaced(self):
        for revision in ("f"*40, self.first+"-dirty"):
            self.install(revision)
            with self.assertRaisesRegex(HubiError, "not on GitHub"):
                self.run_update()
        self.assertFalse(self.seen.exists())
        (self.root/".local/lib/hubi6/REVISION").unlink()
        with self.assertRaisesRegex(HubiError, "not installed"):
            self.run_update()

    def test_back_works_without_the_network(self):
        self.install(self.first)
        self.run_update()
        self.install("f"*40)
        self.assertEqual(update.run(self.c, back=True, url=str(self.root/"nowhere")), 3)
        self.assertTrue(self.seen.read_text().startswith("--back|"))

    def test_going_back_can_also_not_wait_and_is_never_advised_as_an_update(self):
        for words, now, back in (([], False, False), (["--now"], True, False), (["--back"], False, True), (["--now", "--back"], True, True)):
            args = cli.parser().parse_args(["update", *words])
            self.assertEqual((args.now, args.back), (now, back))
            with patch.object(update, "run", return_value=0) as run:
                self.assertEqual(cli.execute(args), 0)
            self.assertEqual(run.call_args.args[1:], (now, back))
        self.assertEqual((upgrade_v6.insist(False), upgrade_v6.insist(True)), ("make upgrade ARGS=--now", 'make upgrade ARGS="--back --now"'))
        with patch.dict(os.environ, HUBI_UPDATE="1"):
            self.assertEqual((upgrade_v6.insist(False), upgrade_v6.insist(True)), ("hubi update --now", "hubi update --back --now"))
            for back in (False, True):                               # what it advises is what the parser takes
                self.assertEqual(cli.parser().parse_args(upgrade_v6.insist(back).split()[1:]).back, back)

    def test_a_failed_download_changes_nothing(self):
        self.install(self.first)
        self.run_update()
        self.seen.unlink()
        with self.assertRaisesRegex(HubiError, "nothing changed"):
            update.run(self.c, url=str(self.root/"nowhere"))
        self.assertFalse(self.seen.exists())
        self.assertTrue((self.c.cache_base/"upgrade/source/tools/upgrade_v6.py").is_file())

    def test_the_menu_does_not_ask_for_an_uninstalled_or_local_version(self):
        with patch.object(update.threading, "Thread") as thread:
            update.watch(self.c)
            self.install(self.first+"-dirty")
            update.watch(self.c)
            thread.assert_not_called()
            self.install(self.first)
            update.watch(self.c)
            thread.assert_called_once()


if __name__ == "__main__":
    unittest.main()
