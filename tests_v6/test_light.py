"""Light Claude settings: what Hubi passes with --settings, and what a wrong file does. No runtime needed."""
import json
from pathlib import Path
import tempfile
import unittest

from hubi6 import light


class Light(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conf, self.repo = Path(self.tmp.name)/"conf", Path(self.tmp.name)/"repo"
        self.conf.mkdir()
        self.repo.mkdir()

    def write(self, text):
        (self.conf/light.NAME).write_text(text)

    def settings(self):
        return light.settings(self.conf, self.repo)

    def test_defaults_without_a_file(self):
        self.assertEqual(self.settings(), {
            "autoCompactWindow": 280000, "precomputeCompactionEnabled": False, "skillListingMaxDescChars": 100,
            "enabledPlugins": {"dart-flutter@dart-flutter": False}})
        self.assertEqual(light.summary(self.conf), "")

    def test_flutter_stays_where_there_is_a_pubspec(self):
        for place in ("pubspec.yaml", "app/pubspec.yaml"):
            path = self.repo/place
            path.parent.mkdir(exist_ok=True)
            path.write_text("name: x\n")
            self.assertNotIn("enabledPlugins", self.settings(), place)
            path.unlink()
        deep = self.repo/"a/b/pubspec.yaml"
        deep.parent.mkdir(parents=True)
        deep.write_text("name: x\n")
        self.assertIn("enabledPlugins", self.settings())

    def test_the_owners_file_changes_only_what_it_names(self):
        self.write('window = 400000\nconnectors = false\n[plugins]\n')
        found = self.settings()
        self.assertEqual(found["autoCompactWindow"], 400000)
        self.assertEqual(found["skillListingMaxDescChars"], 100)
        self.assertIs(found["disableClaudeAiConnectors"], True)
        self.assertNotIn("enabledPlugins", found)

    def test_enabled_false_passes_nothing(self):
        self.write("enabled = false\n")
        self.assertEqual(self.settings(), {})

    def flags(self, name):
        return light.flags(self.conf, name)

    def test_model_and_effort_are_the_owners_own_unless_the_file_says(self):
        self.assertEqual(self.flags("praca-rev"), [])
        self.write('effort = "medium"\n[sessions."*-rev"]\nmodel = "sonnet"\n[sessions."tv-rev"]\neffort = "low"\n')
        self.assertEqual(self.flags("praca-master"), ["--effort", "medium"])
        self.assertEqual(self.flags("praca-rev"), ["--model", "sonnet", "--effort", "medium"])
        self.assertEqual(self.flags("tv-rev"), ["--model", "sonnet", "--effort", "low"])
        self.write('effort = "medium"\n[sessions."*-rev"]\neffort = ""\n')
        self.assertEqual(self.flags("tv-rev"), [])                       # back to the owner's /effort
        self.write('enabled = false\nmodel = "sonnet"\n')
        self.assertEqual(self.flags("tv-rev"), [])

    def test_a_wrong_file_never_stops_a_start_and_is_shown(self):
        good = self.settings()
        for text in ("window = ", "window = 50000", 'window = "duże"', "window = true", "descriptions = 0", "enabled = 1",
                     "okno = 5", "plugins = 3", 'effort = "turbo"', 'model = "--x"', "model = 3", "sessions = 1", '[sessions]\na = 1',
                     '[sessions.a]\nwindow = 1', '[sessions.a]\neffort = "x"', '[plugins]\n"a@b" = "x/y"', '[plugins]\n"a@b" = 1'):
            self.write(text)
            self.assertEqual(self.settings(), good, text)
            self.assertIn("lekko.toml", light.summary(self.conf), text)
        self.write("window = "+"["*100000)              # RecursionError inside tomllib
        self.assertEqual(self.settings(), good)
        self.assertIn("Lekkie sesje", light.summary(self.conf))
        (self.conf/light.NAME).write_bytes(b"\xff\xfe")
        self.assertEqual(self.settings(), good)

    def test_it_is_json(self):
        json.dumps(self.settings())


if __name__ == "__main__":
    unittest.main()
