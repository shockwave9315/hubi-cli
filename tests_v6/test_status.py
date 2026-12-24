"""Claude's own session file: which live session waits on a dialog of the owner."""
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from hubi6.core.model import HubiError, State
from hubi6.services import App


class Asking(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home/".claude/sessions").mkdir(parents=True)
        self.app = SimpleNamespace(c=SimpleNamespace(home=self.home))
        self.app.claude_session = lambda w: App.claude_session(self.app, w)
        self.app.claude_statuses = lambda ws: App.claude_statuses(self.app, ws)

    def tearDown(self):
        self.tmp.cleanup()

    def w(self, pid, status, repo="/r/ha", kind="claude", state=State.RUNNING, file_repo=None):
        (self.home/".claude/sessions"/f"{pid}.json").write_text(json.dumps({"pid": pid, "cwd": file_repo or repo, "status": status}))
        return SimpleNamespace(record=SimpleNamespace(id=f"id{pid}", kind=kind, repo=SimpleNamespace(path=repo)),
                               state=state, session=SimpleNamespace(pid=pid))

    def test_only_live_claude_sessions_on_a_dialog(self):
        workloads = [self.w(1, "waiting"), self.w(2, "idle"), self.w(3, "busy"),
                     self.w(4, "waiting", kind="codex"), self.w(5, "waiting", state=State.EXITED),
                     self.w(6, "waiting", file_repo="/inny")]            # a file of another process/repo
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}):
            self.assertEqual(App.asking(self.app, workloads), {"id1"})

    def test_missing_or_broken_file_is_not_asking(self):
        w = self.w(7, "waiting")
        (self.home/".claude/sessions/7.json").write_text("{zepsute")
        self.assertEqual(App.asking(self.app, [w]), set())
        (self.home/".claude/sessions/7.json").unlink()
        self.assertEqual(App.asking(self.app, [w]), set())


class Capture(unittest.TestCase):
    """The menu's periodic capture never undoes what the hook wrote after /clear."""
    def capture(self, bound):
        wrote = []
        store = SimpleNamespace(bindings=lambda: [], binding=lambda key: {"conversation": "nowa", "bound": bound},
                                bind_conversation=lambda r, c: wrote.append(c))
        app = SimpleNamespace(store=store, claude_conversation=lambda w: "stara")
        App.capture_conversations(app, [SimpleNamespace(state=State.RUNNING, record=SimpleNamespace(kind="claude", key="k"))])
        return wrote

    def test_a_newer_binding_wins(self):
        self.assertEqual(self.capture(time.time()+5), [])
        self.assertEqual(self.capture(time.time()-5), ["stara"])


class SavedFile(unittest.TestCase):
    ID = "22222222-2222-4222-8222-222222222222"

    def find(self, conversation, files=1):
        with tempfile.TemporaryDirectory() as tmp:
            for day in range(files):
                folder = Path(tmp, ".codex/sessions/2026/12", str(day))
                folder.mkdir(parents=True)
                (folder/f"rollout-x-{self.ID}.jsonl").touch()
            app = SimpleNamespace(c=SimpleNamespace(home=Path(tmp)), store=SimpleNamespace(conversation=conversation))
            found = App.codex_saved_file(app, SimpleNamespace(record=SimpleNamespace(key="k")))
            return found and Path(found).name

    def test_the_bound_conversation_or_nothing(self):
        def damaged(key):
            raise HubiError("Saved conversation of this session is unreadable; start a new conversation")
        self.assertEqual(self.find(lambda key: self.ID), f"rollout-x-{self.ID}.jsonl")
        self.assertIsNone(self.find(lambda key: None))
        self.assertIsNone(self.find(lambda key: self.ID, files=2))
        self.assertIsNone(self.find(damaged))


if __name__ == "__main__":
    unittest.main()
