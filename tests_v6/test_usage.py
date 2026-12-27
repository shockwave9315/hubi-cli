"""`hubi usage`: what the transcripts say about tokens, by session. No runtime needed."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from hubi6 import usage

NOW = 1_798_300_000


def step(ident, at, new=0, again=0, out=0, model="claude-opus-5-6", short=0):
    return {"type": "assistant", "timestamp": datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z"),
            "message": {"id": ident, "model": model, "usage": {
                "input_tokens": 0, "cache_creation_input_tokens": new, "cache_read_input_tokens": again, "output_tokens": out,
                "cache_creation": {"ephemeral_5m_input_tokens": short, "ephemeral_1h_input_tokens": new-short}}}}


class Usage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.base = self.home/".claude/projects"

    def write(self, place, *entries, title=None):
        path = self.base/place
        path.parent.mkdir(parents=True, exist_ok=True)
        named = [{"type": "custom-title", "customTitle": title}] if title else []
        path.write_text("".join(json.dumps(e)+"\n" for e in [*named, *entries])+'{"usage": half a line')
        return path

    def collect(self, since=NOW-86400):
        return usage.collect(self.base, since)

    def test_a_growing_step_counts_once_and_the_last_version_wins(self):
        self.write("p/a.jsonl", step("m1", NOW, new=1_000_000, out=10), step("m1", NOW, new=1_000_000, out=1_000_000), title="praca-master")
        rows, unknown = self.collect()
        self.assertEqual((len(rows), unknown), (1, {}))
        self.assertEqual((rows[0]["name"], rows[0]["steps"], rows[0]["parts"]), ("praca-master", 1, [8.0, 0.0, 20.0]))

    def test_a_copied_conversation_is_not_counted_twice(self):
        self.write("p/a.jsonl", step("m1", NOW, again=1_000_000))
        self.write("p/b.jsonl", step("m1", NOW, again=1_000_000), step("m2", NOW+1, again=1_000_000))
        rows, _ = self.collect()
        self.assertAlmostEqual(sum(r["cost"] for r in rows), .4)

    def test_older_steps_stay_out(self):
        self.write("p/a.jsonl", step("m1", NOW-90000, out=1000), step("m2", NOW, out=1000))
        self.assertEqual(self.collect()[0][0]["steps"], 1)
        self.assertEqual(self.collect(NOW+10), ([], {}))

    def test_a_helper_counts_to_its_session_at_its_own_price(self):
        self.write("p/a.jsonl", step("m1", NOW, out=1_000_000), title="praca-master")
        self.write("p/a/subagents/agent-x.jsonl", step("h1", NOW, new=80_000, short=80_000, out=1_000_000, model="claude-haiku-5-5-20260601"))
        rows, _ = self.collect()
        self.assertEqual((len(rows), rows[0]["steps"]), (1, 1))
        self.assertAlmostEqual(rows[0]["helpers"], .51)
        self.assertAlmostEqual(rows[0]["cost"], 20.51)

    def test_prices(self):
        self.assertEqual(usage.price("claude-opus-5-6[1m]", 1), usage.PRICES["claude-opus-5-6"])
        self.assertEqual(usage.price("claude-opus-5-20260101", 1), usage.PRICES["claude-opus-5"])
        self.assertEqual(usage.price("claude-haiku-5-5", 100_001), usage.HAIKU_LARGE)
        self.assertIsNone(usage.price("claude-opus-50", 1))

    def test_an_unknown_model_is_named_not_guessed(self):
        self.write("p/a.jsonl", step("m1", NOW, out=5, model="claude-nowy-9"), step("m2", NOW, out=5, model="<synthetic>"))
        self.assertEqual(self.collect(), ([], {"claude-nowy-9": 1}))
        self.assertIn("claude-nowy-9 (1)", "\n".join(usage.report([], {"claude-nowy-9": 1}, 7)))

    def test_a_return_after_a_long_break(self):
        self.write("p/a.jsonl", step("m1", NOW, new=1000), step("m2", NOW+100, new=100_000), step("m3", NOW+4000, new=100_000),
                   step("m4", NOW+9000, new=10, again=100_000))
        self.assertAlmostEqual(self.collect()[0][0]["returns"], .8)

    def test_the_report_joins_conversations_of_one_session(self):
        self.write("p/a.jsonl", step("m1", NOW, again=100_000, out=1000), title="praca-master")
        self.write("p/b.jsonl", step("m2", NOW, again=300_000, out=1000), title="praca-master")
        self.write("-home-x-inne/c.jsonl", step("m3", NOW, out=100))
        text = "\n".join(usage.report(*self.collect(), 7))
        self.assertEqual(text.count("praca-master"), 1)
        self.assertIn("200 tys.", text)
        self.assertIn("home-x-inne", text)
        self.assertIn("Nic w tym czasie", "\n".join(usage.report([], {}, 7)))

    def test_odd_entries_break_nothing(self):
        odd = step("m1", NOW, out=5)
        odd["message"]["usage"].update(output_tokens="x", cache_creation=None, cache_read_input_tokens=-5)
        self.write("p/a.jsonl", odd, {"type": "assistant", "message": "usage"}, ["usage"], {"type": "assistant", "timestamp": None, "message": {"usage": {"output_tokens": 3}}})
        self.assertEqual(self.collect(), ([], {}))
        self.assertEqual(usage.collect(self.home/"brak", 0), ([], {}))

    def test_json_and_another_claude_folder(self):
        self.write("p/a.jsonl", step("m1", datetime.now().timestamp(), out=1000), title="praca-master")
        said = []
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home/".claude")}):
            usage.run(SimpleNamespace(home=self.home/"gdzie indziej"), 7, True, said.append)
        found = json.loads(said[0])
        self.assertEqual((found["sessions"][0]["name"], found["days"]), ("praca-master", 7))


if __name__ == "__main__":
    unittest.main()
