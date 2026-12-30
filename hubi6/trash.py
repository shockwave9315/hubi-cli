"""Deleting a repository: from the disk into Hubi's trash, from GitHub only by typing its name.

The trash is a hidden directory next to the repositories, so a move is one atomic
rename that needs no space, and everything comes back with it: uncommitted work,
ignored files, branches nobody pushed. Hubi never empties it.
"""
import os
from pathlib import Path
import time
import uuid

from .config import private_dir
from .core.model import HubiError, State
from .github import rename_noreplace

TRASH = ".hubi6-kosz"                                 # discovery skips .hubi6-*


class Trash:
    def __init__(self, app):
        self.app, self.c, self.root = app, app.c, app.c.repos/TRASH

    def in_use(self, path):
        """Hubi sessions in this repository or in an extra working tree of it, whose Git data is here;
        also ended ones whose last screen is still kept."""
        s = self.app.runtime_snapshot()
        if not s.tmux_known or not s.systemd_known:
            raise HubiError("Runtime state UNKNOWN; inspect with: hubi doctor")
        return [w for w in s.workloads if w.state != State.STOPPED and
                any(Path(p).is_relative_to(path) for p in (w.record.repo.path, w.record.repo.git_dir))]

    def check(self, ref):
        """Refuses what must not move; returns what is only on this computer, in words, [] when GitHub has it all."""
        path = Path(ref.path)
        if ref.plain or path.parent != self.c.repos:
            raise HubiError("Only a repository directly in the repository directory can be deleted")
        if Path(ref.git_dir) != path/".git":
            raise HubiError("This is an extra working tree of another repository; remove it with: git worktree remove")
        if self.in_use(path):
            raise HubiError("A session is open in this repository; stop it first")
        return self.only_here(ref)

    def only_here(self, ref):
        def lines(*argv):
            done = self.app.r.run(["git", "-C", ref.path, *argv], env=self.app.git.env(), timeout=60, check=False)
            return None if done.returncode else [line for line in done.stdout.splitlines() if line.strip()]
        trees = lines("worktree", "list", "--porcelain")
        if trees is not None:                          # the first is this one; "prunable" ones are gone already
            trees = trees[:max(0, sum(t.startswith("worktree ") for t in trees)-1-sum(t.startswith("prunable") for t in trees))]
        ignored = lines("status", "--porcelain", "--ignored", "--untracked-files=normal")  # a whole directory counts as one
        head = [] if lines("rev-parse", "--verify", "--quiet", "HEAD") is None else ["HEAD"]       # none before the first commit
        found = (("poza commitami", lines("status", "--porcelain", "--untracked-files=all")),
                 ("pomijane przez Gita", ignored and [line for line in ignored if line.startswith("!! ")]),
                 ("niewysłane commity", lines("rev-list", *head, "--branches", "--tags", "--not", "--remotes")),
                 ("git stash", lines("stash", "list")),
                 ("inne worktree", trees))
        out = [f"{words}: {len(what)}" for words, what in found if what]
        if any(what is None for _, what in found):
            out.append("nie udało się sprawdzić wszystkiego")
        return out

    def put(self, ref):
        """Move a checked repository to the trash; back at once when a session started meanwhile."""
        path = Path(ref.path)
        self.app.git.validate(ref)
        private_dir(self.root, create=True)
        place = self.root/(time.strftime("%Y%m%d-%H%M%S-")+uuid.uuid4().hex[:6])
        place.mkdir(mode=0o700)
        try:
            self.move(path, place/path.name)
            try:
                if self.in_use(path):
                    raise HubiError("A session is open in this repository; stop it first")
            except BaseException:
                self.move(place/path.name, path)
                raise
        except BaseException:
            if not any(place.iterdir()):
                place.rmdir()
            raise
        return place/path.name

    @staticmethod
    def move(source, destination):
        try:
            rename_noreplace(source, destination)
        except HubiError as e:
            raise HubiError(f"Could not move the repository; it is at {source}") from e

    def list(self):
        """(name, when, path), newest first."""
        found = []
        try:
            places = sorted(self.root.iterdir(), reverse=True)
        except FileNotFoundError:
            return []
        for place in places:
            try:
                when = time.strftime("%d.%m.%Y %H:%M", time.strptime(place.name[:15], "%Y%m%d-%H%M%S"))
                found += [(p.name, when, p) for p in place.iterdir()]
            except (OSError, ValueError):
                continue
        return found

    def undo(self, name):
        """The repository of this name deleted last goes back to its place."""
        source = next((p for n, _, p in self.list() if n == name), None)
        if source is None:
            raise HubiError(f"No repository {name} in the trash; see: hubi delete --list")
        destination = self.c.repos/name
        if os.path.lexists(destination):
            raise HubiError("Destination exists; nothing overwritten")
        self.move(source, destination)
        try:
            source.parent.rmdir()
        except OSError:                                # someone put more in there; the repository is back anyway
            pass
        return destination
