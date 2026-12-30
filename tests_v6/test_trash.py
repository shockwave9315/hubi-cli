"""Deleting a repository: what is refused, what is said first, and that everything comes back."""
from dataclasses import replace
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace as N
from unittest.mock import patch

from hubi6 import cli
from hubi6.adapters.git import Git
from hubi6.adapters.process import Runner
from hubi6.config import Config
from hubi6.core.model import HubiError, State
from hubi6.github import GitHub
from hubi6.trash import TRASH, Trash
from tests_v6.support import LAB, bootstrap, repo


class Deleting(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repos = self.root/"repos"
        self.c = replace(Config.load(), repos=self.repos, home_workspace=self.root, cache_base=self.root/"cache")
        r = Runner()
        self.workloads, self.known = [], True
        self.app = N(c=self.c, r=r, git=Git(self.c, r), runtime_snapshot=lambda: N(tmux_known=self.known, systemd_known=True, workloads=list(self.workloads)))
        self.trash = Trash(self.app)
        self.path = self.repos/"alpha"
        remote = self.root/"remote.git"
        self.path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "one")
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "origin", "main")

    def git(self, *argv, cwd=None):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *argv], cwd=cwd or self.path, check=True, capture_output=True)

    def ref(self, name="alpha"):
        return self.app.git.resolve(name)

    def session(self, path, state=State.RUNNING, git_dir=""):
        return N(state=state, record=N(repo=N(path=str(path), git_dir=str(git_dir or Path(path)/".git"))))

    def test_it_says_what_github_does_not_have(self):
        self.assertEqual(self.trash.check(self.ref()), [])
        self.git("commit", "-q", "--allow-empty", "-m", "two")
        self.git("checkout", "-q", "-b", "side")
        self.git("commit", "-q", "--allow-empty", "-m", "three")
        self.git("checkout", "-q", "--detach")
        self.git("commit", "-q", "--allow-empty", "-m", "four, on no branch")
        (self.path/"kept").write_text("x")
        self.git("add", "kept")
        self.git("stash")
        (self.path/"folder").mkdir()                          # a whole untracked directory counts file by file
        for name in ("new", "folder/a", "folder/b"):
            (self.path/name).write_text("x")
        self.git("worktree", "add", "-q", "--detach", str(self.root/"extra"))
        self.assertEqual(self.trash.check(self.ref()), ["poza commitami: 3", "niewysłane commity: 3", "git stash: 1",
                                                        "inne worktree: 1"])

    def test_ignored_files_and_commits_only_a_tag_holds_are_said_too(self):
        (self.path/".gitignore").write_text(".env\nnode_modules/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "ignore")
        self.git("push", "-q", "origin", "main")
        self.assertEqual(self.trash.check(self.ref()), [])
        (self.path/".env").write_text("only here")
        (self.path/"node_modules").mkdir()
        for name in "abc":
            (self.path/"node_modules"/name).write_text("x")
        self.assertEqual(self.trash.check(self.ref()), ["pomijane przez Gita: 2"])
        self.git("checkout", "-q", "--detach")
        self.git("commit", "-q", "--allow-empty", "-m", "tagged")
        self.git("tag", "only-here")
        self.git("checkout", "-q", "main")
        self.assertEqual(self.trash.check(self.ref()), ["pomijane przez Gita: 2", "niewysłane commity: 1"])

    def test_a_repository_without_commits_or_a_damaged_one_can_go_too(self):
        empty = self.repos/"empty"
        empty.mkdir()
        self.git("init", "-q", cwd=empty)
        self.assertEqual(self.trash.check(self.ref("empty")), [])
        (empty/".git/config").write_text("[broken")
        with patch.object(self.app.git, "validate"):
            self.assertEqual(self.trash.check(self.ref("empty")), ["nie udało się sprawdzić wszystkiego"])

    def test_everything_comes_back(self):
        (self.path/".gitignore").write_text(".env")
        (self.path/".env").write_text("only here")
        inode = self.path.stat().st_ino
        place = self.trash.put(self.ref())
        self.assertFalse(self.path.exists())
        self.assertEqual(place.parent.parent, self.repos/TRASH)
        self.assertEqual((self.repos/TRASH).stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.app.git.discover(), ([], []))          # the trash is not a repository
        self.assertEqual([(name, path) for name, _, path in self.trash.list()], [("alpha", place)])
        self.assertEqual(self.trash.undo("alpha"), self.path)
        self.assertEqual(((self.path/".env").read_text(), self.path.stat().st_ino), ("only here", inode))
        self.assertEqual((self.trash.list(), list((self.repos/TRASH).iterdir())), ([], []))
        place = self.trash.put(self.ref())
        (place.parent/"note").write_text("x")                        # someone else's file does not spoil it
        self.assertEqual(self.trash.undo("alpha"), self.path)
        self.assertTrue((self.path/".env").exists() and (place.parent/"note").exists())

    def test_undo_takes_the_newest_and_never_overwrites(self):
        with patch("hubi6.trash.time.strftime", return_value="20260101-100000-"):
            self.trash.put(self.ref())
        self.path.mkdir()
        (self.path/"second").write_text("x")
        self.git("init", "-q")
        self.trash.put(self.ref())
        self.path.mkdir()
        with self.assertRaisesRegex(HubiError, "nothing overwritten"):
            self.trash.undo("alpha")
        self.path.rmdir()
        self.trash.undo("alpha")
        self.assertTrue((self.path/"second").exists())
        self.assertEqual(len(self.trash.list()), 1)
        with self.assertRaisesRegex(HubiError, "No repository beta"):
            self.trash.undo("beta")

    def test_what_must_not_move_is_refused(self):
        with self.assertRaisesRegex(HubiError, "Only a repository directly"):
            self.trash.check(self.app.git.home())
        inner = self.path/"inner"
        inner.mkdir()
        self.git("init", "-q", cwd=inner)
        with self.assertRaisesRegex(HubiError, "Only a repository directly"):
            self.trash.check(self.ref("alpha/inner"))
        self.git("worktree", "add", "-q", "--detach", str(self.repos/"extra"))
        with self.assertRaisesRegex(HubiError, "extra working tree"):
            self.trash.check(self.ref("extra"))
        extra = self.repos/"extra"                           # Git there stops without this repository
        for path, state, git_dir in ((self.path, State.RUNNING, ""), (self.path, State.EXITED, ""), (inner, State.RUNNING, ""),
                                     (extra, State.RUNNING, self.ref("extra").git_dir)):
            self.workloads = [self.session(path, state, git_dir)]
            with self.assertRaisesRegex(HubiError, "session is open"):
                self.trash.check(self.ref())
        self.workloads = [self.session(self.repos/"alpha2"), self.session(self.path, State.STOPPED)]
        self.trash.check(self.ref())
        self.known = False
        with self.assertRaisesRegex(HubiError, "UNKNOWN"):
            self.trash.check(self.ref())

    def test_a_session_that_starts_at_that_moment_gets_its_repository_back(self):
        ref = self.ref()
        self.workloads = [self.session(self.path)]
        with self.assertRaisesRegex(HubiError, "session is open"):
            self.trash.put(ref)
        self.assertTrue((self.path/".git").is_dir())
        self.assertEqual(list((self.repos/TRASH).iterdir()), [])

    def command(self, *words, answers=(), tty=True):
        out, asked = io.StringIO(), list(answers)
        with patch.object(cli.sys, "stdin", N(isatty=lambda: tty)), patch.object(cli.sys, "stdout", out), \
                patch("builtins.input", side_effect=lambda question: asked.pop(0)):
            code = cli.delete(self.app, cli.parser().parse_args(["delete", *words]))
        self.assertEqual(asked, [])
        return code, out.getvalue()

    def test_the_command_needs_a_person(self):
        for words in (("alpha",), ("alpha", "--github"), ("owner/alpha", "--github")):
            with self.assertRaisesRegex(HubiError, "needs a person"):
                self.command(*words, tty=False)
        with self.assertRaisesRegex(HubiError, "Give a repository name"):
            self.command()
        self.assertEqual(self.command("alpha", answers=["nie"])[0], 1)
        self.assertTrue(self.path.is_dir())

    def test_the_command_leaves_github_alone_unless_told(self):
        self.git("remote", "set-url", "origin", "https://github.com/owner/alpha.git")
        with patch.object(GitHub, "deletable", side_effect=lambda name: name) as deletable, patch.object(GitHub, "delete") as delete:
            code, out = self.command("alpha", answers=["tak"])
            self.assertEqual((code, deletable.call_count), (0, 0))
            self.assertIn("Na GitHubie zostaje owner/alpha", out)
            self.assertIn("alpha", self.command("--list")[1])
            self.assertEqual(self.command("alpha", "--undo", tty=False)[0], 0)
            self.assertTrue(self.path.is_dir())
            self.command("alpha", "--github", answers=["tak", "owner/alpha"])
            delete.assert_called_once_with("owner/alpha", "owner/alpha")
            self.assertFalse(self.path.exists())
            self.command("owner/elsewhere", "--github", answers=["owner/elsewhere"])      # not on this disk
            self.assertEqual(delete.call_args.args, ("owner/elsewhere", "owner/elsewhere"))


@unittest.skipUnless(LAB, "a real session requires the disposable UID")
class WithARealSession(unittest.TestCase):
    def test_an_open_session_keeps_its_repository(self):
        app = bootstrap()
        path = repo("doomed")
        trash = Trash(app)
        started = app.start("terminal", str(path), "praca")
        try:
            with self.assertRaisesRegex(HubiError, "session is open"):
                trash.check(app.git.resolve("doomed"))
        finally:
            app.stop(started.id)
        ref = app.git.resolve("doomed")
        trash.check(ref)
        trash.put(ref)
        self.assertFalse(path.exists())
        self.assertNotIn(str(path), [r.path for r in app.git.discover()[0]])
        trash.undo("doomed")
        again = app.start("terminal", str(path), "praca")               # and it works again after coming back
        app.stop(again.id)


if __name__ == "__main__":
    unittest.main()
