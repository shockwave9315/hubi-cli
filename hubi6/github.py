from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
import re
import shutil
import time
import uuid

from .adapters.git import normalized_origin, reference
from .config import private_dir
from .core.model import HubiError, display
from .storage import atomic_json, private_json


FIELDS = "nameWithOwner,url,isPrivate,isFork,isArchived,description,pushedAt"


def repo_name(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+", value, re.ASCII) or value.split("/")[1] in (".", ".."):
        raise HubiError("Expected GitHub owner/repository")
    return value


@dataclass
class Catalogue:
    repos: list
    cached: bool
    stale: bool
    error: str = ""


class GitHub:
    def __init__(self, app):
        self.app, self.c, self.r = app, app.c, app.r
        key = hashlib.sha256(self.c.github_owner.encode()).hexdigest()[:16]
        self.cache = self.c.cache_base/("github-"+key+".json")

    def cached(self):
        try:
            data = private_json(self.cache)
            repos = self.validate(data["repos"])
            return Catalogue(repos, True, time.time()-data["time"] > self.c.github_ttl)
        except (OSError, ValueError, HubiError, KeyError, TypeError):
            return None

    @staticmethod
    def validate(data):
        if not isinstance(data, list):
            raise HubiError("GitHub returned invalid JSON")
        repos = []
        for item in data:
            if not isinstance(item, dict):
                raise HubiError("Invalid repository metadata")
            name = repo_name(item.get("nameWithOwner", ""))
            repos.append({"nameWithOwner": name, "url": "https://github.com/"+name,
                          "isPrivate": bool(item.get("isPrivate")), "isFork": bool(item.get("isFork")),
                          "isArchived": bool(item.get("isArchived")), "description": str(item.get("description") or ""),
                          "pushedAt": str(item.get("pushedAt") or "")})
        return sorted(repos, key=lambda r: r["nameWithOwner"].lower())

    def list(self, refresh=False, offline=False):
        cache = self.cached()
        if offline:
            if cache:
                return cache
            raise HubiError("No GitHub cache available offline")
        if cache and not cache.stale and not refresh:
            return cache
        try:
            limit = 100
            deadline = time.monotonic()+30
            while True:
                args = ["gh", "repo", "list"]
                if self.c.github_owner:
                    args.append(self.c.github_owner)
                args += ["--json", FIELDS, "--limit", str(limit)]
                result = self.r.run(args, timeout=max(0.1, deadline-time.monotonic()))
                data = self.validate(json.loads(result.stdout))
                if len(data) < limit:
                    break
                if limit >= 102400 or time.monotonic() >= deadline:
                    raise HubiError("GitHub discovery limit/timeout reached; refusing a truncated catalogue")
                limit *= 2  # gh paginates internally up to --limit
            if not self.c.github_owner:
                # repo list only lists owned repositories. Include collaborators
                # and organization memberships using the same gh authentication.
                # Decode successive page arrays: works with gh 2.46 (no --slurp).
                result = self.r.run(["gh", "api", "--paginate", "user/repos?per_page=100&affiliation=owner,collaborator,organization_member"],
                                    timeout=max(.1, deadline-time.monotonic()))
                rest = result.stdout.lstrip()
                decoder = json.JSONDecoder()
                accessible = []
                while rest:
                    page, end = decoder.raw_decode(rest)
                    if not isinstance(page, list):
                        raise HubiError("Invalid GitHub pagination response")
                    accessible.extend({"nameWithOwner": r["full_name"], "isPrivate": r["private"], "isFork": r["fork"],
                                       "isArchived": r["archived"], "description": r.get("description"), "pushedAt": r.get("pushed_at")}
                                      for r in page)
                    rest = rest[end:].lstrip()
                combined = {r["nameWithOwner"].lower(): r for r in data+self.validate(accessible)}
                data = sorted(combined.values(), key=lambda r: r["nameWithOwner"].lower())
            private_dir(self.c.cache_base, create=True)
            atomic_json(self.cache, {"time": time.time(), "repos": data})
            return Catalogue(data, False, False)
        except (HubiError, ValueError, KeyError, TypeError) as e:
            if cache:
                cache.stale, cache.error = True, "GitHub unavailable; showing saved catalogue"
                return cache
            raise HubiError("GitHub discovery failed; check gh auth status or try offline cache") from e

    def view(self, catalogue):
        local, _ = self.app.git.discover()
        origins = {}
        for ref in local:
            if ref.origin:
                origins.setdefault(ref.origin, []).append(ref.path)
        return [dict(repo, local_paths=origins.get(normalized_origin(repo["url"]), []),
                     local=bool(origins.get(normalized_origin(repo["url"])))) for repo in catalogue.repos]

    def owner(self):
        """Whose account a new repository goes to."""
        if self.c.github_owner:
            return self.c.github_owner
        result = self.r.run(["gh", "api", "user", "--jq", ".login"], timeout=20, check=False)
        login = result.stdout.strip()
        if result.returncode and not re.search(r"auth|401", result.stderr or "", re.IGNORECASE):    # no network, say
            raise HubiError("GitHub did not say whose account this is: "+safe_error(result.stderr or "gh returned no diagnostic"))
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", login, re.ASCII):
            raise HubiError("GitHub does not know who you are; run: gh auth login")
        return login

    def new_name(self, name):
        """A name GitHub takes unchanged and that is free in the workspace."""
        name = name.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", name, re.ASCII) or name.lower().endswith((".git", ".wiki")):
            raise HubiError("Repository name: letters without accents, digits, - _ . and no spaces")
        if os.path.lexists(self.c.repos/name):
            raise HubiError("Destination exists; nothing overwritten")
        return name

    def create(self, name, private=True, owner=""):
        """A new repository on GitHub with a README, cloned into the workspace."""
        full = repo_name((owner or self.owner())+"/"+self.new_name(name))
        try:
            result = self.r.run(["gh", "repo", "create", full, "--private" if private else "--public", "--add-readme"],
                                timeout=60, check=False)
        except HubiError as e:
            if "TimeoutExpired" in str(e):
                raise HubiError(f"GitHub did not answer in time; check whether {full} exists before trying again") from e
            raise
        if result.returncode:
            detail = safe_error(result.stderr or result.stdout or "gh returned no diagnostic")
            if "already exists" in detail:
                raise HubiError(f"GitHub already has a repository {full}")
            raise HubiError(f"GitHub did not create the repository: {detail}")
        self.cache.unlink(missing_ok=True)               # the saved list does not have it
        for wait in (1, 3, 0):                          # GitHub may need a moment before it serves a new one
            try:
                return self.clone(full)
            except HubiError as e:
                failure = e
                time.sleep(wait)
        raise HubiError(f"Created {full} on GitHub, but not downloaded: {failure}")

    def deletable(self, name):
        """The exact name of a repository this account may delete; asked fresh, never from the saved list."""
        name = repo_name(name)
        result = self.r.run(["gh", "api", "--hostname", "github.com", "repos/"+name, "--jq", "[.full_name, .permissions.admin]"], timeout=20, check=False)
        if result.returncode:
            if "404" in (result.stderr or ""):
                raise HubiError(f"GitHub has no repository {name} that you can see")
            raise HubiError("GitHub did not answer about the repository: "+safe_error(result.stderr or "gh returned no diagnostic"))
        try:
            full, admin = json.loads(result.stdout)
            full = repo_name(full)
        except (ValueError, TypeError) as e:
            raise HubiError("Invalid repository metadata") from e
        if full.lower() != name.lower():                 # GitHub forwards an old name to the new one
            raise HubiError(f"The repository {name} is now called {full}; delete it by that name")
        if admin is not True:
            raise HubiError(f"You may not delete {full} on GitHub")
        return full

    def delete(self, name, typed):
        """Delete from GitHub, perhaps for good. `typed` is what the person wrote: the whole name, nothing less."""
        if typed.strip().lower() != repo_name(name).lower():
            raise HubiError("The name does not match; nothing deleted on GitHub")
        try:
            result = self.r.run(["gh", "api", "--hostname", "github.com", "--method", "DELETE", "repos/"+name], timeout=60, check=False)
        except HubiError as e:
            if "TimeoutExpired" in str(e):
                raise HubiError(f"GitHub did not answer in time; check whether {name} is still there") from e
            raise
        if result.returncode:
            if "delete_repo" in (result.stderr or ""):    # gh names the missing scope; another 403 is a rule of the owner's
                raise HubiError("GitHub does not let this login delete repositories; run once: gh auth refresh -s delete_repo")
            raise HubiError("GitHub did not delete the repository: "+safe_error(result.stderr or "gh returned no diagnostic"))
        self.cache.unlink(missing_ok=True)

    @contextmanager
    def clone_lock(self):
        self.c.prepare()
        fd = os.open(self.c.runtime/"clone.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise HubiError("Another clone is in progress") from e
            yield
        finally:
            os.close(fd)

    def cleanup_interrupted(self):
        """Only owned marked staging directories, under the clone lock."""
        for p in self.c.repos.glob(".hubi6-clone-*"):
            try:
                lease = private_json(p/"lease.json")
                if lease["runtime"] != self.c.runtime_id or p.is_symlink() or p.stat().st_uid != os.getuid():
                    continue
                self.stop_clone_unit(lease["unit"])
                shutil.rmtree(p)
            except (OSError, HubiError, KeyError, ValueError):
                continue

    def stop_clone_unit(self, unit):
        pattern = r"hubi6-"+self.c.runtime_id+r"-clone-[a-f0-9]{16}\.service"
        if not re.fullmatch(pattern, unit):
            raise HubiError("Foreign clone unit refused")
        # Unique generation, exact unit, KillMode=control-group, bounded service
        # timeout. This cleans git and credential-helper descendants too.
        self.r.run(["systemctl", "--user", "stop", unit], timeout=10, check=False)

    def clone(self, name):
        name = repo_name(name)
        self.c.repos.mkdir(parents=True, exist_ok=True)
        with self.clone_lock():
            self.cleanup_interrupted()
            origins, _ = self.app.git.discover()
            match = normalized_origin("https://github.com/"+name)
            if any(r.origin == match for r in origins):
                raise HubiError("Repository is already LOCAL")
            destination = self.c.repos/name.split("/")[1]
            if destination.exists() or destination.is_symlink():
                raise HubiError("Destination exists; nothing overwritten")
            token = uuid.uuid4().hex[:16]
            staging = self.c.repos/(".hubi6-clone-"+token)
            staging.mkdir(mode=0o700)
            unit = f"hubi6-{self.c.runtime_id}-clone-{token}.service"
            atomic_json(staging/"lease.json", {"runtime": self.c.runtime_id, "unit": unit})
            try:
                # HTTPS and existing gh credential helper. Never read/store a token.
                started = time.monotonic()
                try:
                    result = self.r.run(["systemd-run", "--user", "--wait", "--pipe", "--collect", "--quiet",
                            "--unit="+unit, "--description=Hubi6 GitHub clone", "--property=KillMode=control-group",
                            "--property=RuntimeMaxSec="+str(self.c.clone_timeout), "--property=TimeoutStopSec=3",
                            "--setenv=HOME="+str(self.c.home), "--setenv=PATH="+os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                            "--setenv=GIT_TERMINAL_PROMPT=0", "--",
                            shutil.which("gh") or "gh", "repo", "clone", "https://github.com/"+name+".git", str(staging/"repo"),
                            "--", "--config", "credential.helper=", "--config", "credential.helper=!gh auth git-credential"],
                            timeout=self.c.clone_timeout+5, check=False)
                except HubiError as e:
                    if "TimeoutExpired" in str(e):
                        raise HubiError(f"Clone timed out after {self.c.clone_timeout:g} s") from e
                    raise HubiError("Clone helper unavailable: "+safe_error(str(e))) from e
                if result.returncode:
                    if time.monotonic()-started >= self.c.clone_timeout:
                        raise HubiError(f"Clone timed out after {self.c.clone_timeout:g} s")
                    detail = safe_error(result.stderr or result.stdout or "gh returned no diagnostic")
                    raise HubiError(f"GitHub clone failed (exit {result.returncode}): {detail}")
                ref = reference(staging/"repo")
                if ref.origin != match:
                    raise HubiError("Cloned origin does not match requested repository")
                # --config clone options persist in .git/config. Remove only
                # the helper values installed by this invocation; subsequent
                # Git operations use the owner's existing gh auth setup.
                self.r.run(["git", "-C", str(staging/"repo"), "config", "--local", "--unset-all",
                            "credential.helper"], check=False)
                # Linux renameat2 NOREPLACE closes the destination-check race.
                rename_noreplace(staging/"repo", destination)
                return reference(destination)
            finally:
                self.stop_clone_unit(unit)
                shutil.rmtree(staging, ignore_errors=True)


def safe_error(value):
    """Bounded gh diagnostic without credentials, known secrets or controls."""
    for key, secret in os.environ.items():
        if secret and any(part in key.upper() for part in ("TOKEN", "SECRET", "API_KEY", "AUTH")):
            value = value.replace(secret, "[REDACTED]")
    value = re.sub(r"(https?://)[^\s/@]+(?::[^\s/@]*)?@", r"\1[REDACTED]@", value)
    value = re.sub(r"(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)", "[REDACTED]", value)
    value = re.sub(r"(?i)(authorization[:=]\s*(?:bearer|token)\s+)\S+", r"\1[REDACTED]", value)
    return display(value.strip()[:2000])


def rename_noreplace(source, destination):
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    fn = getattr(libc, "renameat2", None)
    if fn is None:
        raise HubiError("Atomic no-replace rename requires Linux renameat2")
    result = fn(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    if result:
        error = ctypes.get_errno()
        raise HubiError(f"Atomic clone publish refused (errno {error}); nothing overwritten")
