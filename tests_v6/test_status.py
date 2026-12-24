"""Claude's own session file: which live session waits on a dialog of the owner."""
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from hubi6.core.model import State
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


if __name__ == "__main__":
    unittest.main()
