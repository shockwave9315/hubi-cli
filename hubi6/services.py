import contextlib
import os
import hashlib
import json
import logging
import re
import shlex
from pathlib import Path
import shutil
import sys
import time
import uuid

from . import autostart
from .adapters.git import Git, health, pin_workspace
from .adapters.process import Runner
from .adapters.systemd import Systemd
from .adapters.tmux import Tmux
from .core.model import UUID, HubiError, Record, RepoHealth, State, Unavailable, actions, display_name, key_id, phase_transition
from .inventory import build
from .storage import Store, atomic_json


ALLOW_ENV = ("PATH", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_ORGANIZATION",
             "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
             "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
             "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS")
ALLOW_ENV += ("SSH_AUTH_SOCK", "SHELL", "LANG", "LANGUAGE")
LOCALE_ENV = ("LC_ALL", "LC_CTYPE", "LC_COLLATE", "LC_MESSAGES", "LC_NUMERIC", "LC_TIME", "LC_MONETARY",
              "LC_PAPER", "LC_NAME", "LC_ADDRESS", "LC_TELEPHONE", "LC_MEASUREMENT", "LC_IDENTIFICATION")


def parse_umask(status):
    """The Umask field of /proc/PID/status, or HubiError if absent or invalid."""
    for line in status.splitlines():
        if line.startswith("Umask:"):
            value = line[len("Umask:"):].strip()
            if re.fullmatch(r"[0-7]{1,4}", value, re.ASCII) and int(value, 8) <= 0o777:
                return int(value, 8)
            break
    raise HubiError("Launcher umask unavailable")


def launcher_umask():
    # os.umask() can only be read by setting it. The menu runs a spinner thread,
    # so even a brief change could apply to files it creates meanwhile.
    try:
        with open("/proc/self/status") as f:
            return parse_umask(f.read())
    except OSError as e:
        raise HubiError("Launcher umask unavailable") from e


CODEX_FILE = re.compile(r"rollout-[^/]*-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl", re.ASCII)


def newest_codex_conversation(paths, base, cwd):
    """The ID of newest_codex_file, or None."""
    best = newest_codex_file(paths, base, cwd)
    return best[1] if best else None


def newest_codex_file(paths, base, cwd):
    """(path, conversation ID): of open files, this repository's Codex conversation written last, or None.

    A conversation file starts with its session_meta line: its id must match
    the file name and its cwd the repository. A helper agent's own thread
    (thread_source "subagent") is never the session's conversation.
    """
    best = None
    for path in paths:
        m = CODEX_FILE.fullmatch(os.path.basename(path))
        if not m or not path.startswith(base+"/"):
            continue
        try:
            with open(path, "rb") as f:
                meta = json.loads(f.readline(1 << 20))
            written = os.stat(path).st_mtime_ns
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        p = meta.get("payload")
        if (meta.get("type") != "session_meta" or not isinstance(p, dict) or
                p.get("id") != m.group(1) or p.get("cwd") != cwd):
            continue
        if p.get("thread_source", "user") != "user" or not isinstance(p.get("source", ""), str):
            continue
        if best is None or (written, path) > best[:2]:
            best = (written, path, m.group(1))
    return best[1:] if best else None


class NotReady(Unavailable):
    """The receiver's screen would not take the message as a message."""


class Pasted(HubiError):
    """The text is in the session's input; whether it was submitted is unknown."""


class App:
    def __init__(self, config, runner=None):
        self.c = config
        self.r = runner or Runner()
        self.store = Store(config)
        self.tmux, self.systemd, self.git = Tmux(config, self.r), Systemd(config, self.r), Git(config, self.r)

    def snapshot(self, *, include_other=False):
        return build(self.c, self.store, self.tmux, self.systemd, self.git, include_other=include_other)

    def runtime_snapshot(self):
        # Lifecycle never scans repositories or touches unrelated workspaces.
        return build(self.c, self.store, self.tmux, self.systemd, self.git,
                     include_repos=False, include_health=False)

    def anchored(self, snapshot=None):
        s = snapshot or self.runtime_snapshot()
        u = s.service
        if not s.tmux_known or not s.systemd_known or not u or u.active != "active" or u.pid <= 0 or s.server_pid != u.pid:
            raise HubiError("Runtime unavailable or unowned; run hubi doctor")
        try:
            with open(f"/proc/{u.pid}/cgroup") as f:
                cg = f.read().strip()
            owner = os.stat(f"/proc/{u.pid}").st_uid
            socket_owner = self.c.socket.stat().st_uid
        except OSError as e:
            raise HubiError("Cannot verify tmux server ownership") from e
        if cg != "0::"+u.cgroup or not u.cgroup.endswith("/"+self.c.service) or owner != os.getuid() or socket_owner != os.getuid():
            raise HubiError("tmux server cgroup/UID mismatch")
        after = self.systemd.unit(self.c.service)
        if (after.active, after.pid, after.cgroup, after.invocation) != (u.active, u.pid, u.cgroup, u.invocation):
            raise HubiError("Runtime generation changed")
        return s

    def preflight(self):
        self.c.prepare()
        if self.systemd.linger() != "yes":
            raise HubiError(f"Creation requires Linger=yes; run loginctl enable-linger {self.c.user}")
        if not self.systemd.capabilities():
            raise HubiError("Full-cgroup kill support unavailable")
        s = self.anchored()
        if s.service.restart != "always":
            raise HubiError("Runtime service must use Restart=always")
        self.tmux.enforce()
        return s

    def find(self, identity, snapshot=None, *, health_check=True):
        if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{8,20}(?:-[a-f0-9]{0,16})?", identity):
            raise HubiError("Workload ID requires at least 8 hexadecimal characters; use hubi list")
        s = snapshot or self.runtime_snapshot()
        matches = [w for w in s.workloads if w.record.id == identity or w.record.id.startswith(identity)]
        if len(matches) != 1:
            raise HubiError("Workload ID missing or ambiguous; use hubi list")
        w = matches[0]
        if snapshot is None and health_check:
            w.repo_health = health(w.record.repo)
        return w

    def pane(self, kind, repo, instance="primary"):
        """The running workload of (type, repository, name), for tools that send to its pane.

        A pane ID such as %14 belongs to one generation: stop and start create a
        new tmux session, and after a restart of the tmux server the numbering
        starts again, so a remembered ID can even name another session. Tools
        address sessions by name and resolve the pane when they send.
        Read-only: nothing is created, written or signalled.
        """
        key = key_id(kind, self.git.resolve(repo).path, instance)
        s = self.runtime_snapshot()
        if s.runtime_health == "DOWN":
            raise HubiError("Runtime is not running; run hubi doctor")
        if not s.tmux_known or not s.systemd_known:
            raise HubiError("Runtime state UNKNOWN; cannot resolve the pane")
        same = [w for w in s.workloads if w.record.key == key]
        live = [w for w in same if w.state in (State.RUNNING, State.ATTACHED)]
        if len(live) > 1:
            raise HubiError("Several running generations; use hubi list")
        if live:
            return live[0]
        if same:
            raise Unavailable(f"Workload is {same[0].state.value}, not running: {same[0].record.id}")
        raise Unavailable("No such session; use hubi list")

    def send(self, kind, repo, instance, text, *, enter=True, ready=None):
        """Deliver text to a running session by name, as if pasted, then press Enter.

        The pane is resolved at this moment, so restarts never strand a sender.
        The text arrives as one bracketed paste: an agent sees one message, never
        keystrokes. Control characters other than newline and tab are refused,
        because they could end the paste early and act as keys.

        ready(screen, x, y) is asked right before the paste, under the same
        lock; False means nothing is typed (NotReady).
        """
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if not text.strip():
            raise HubiError("Message is empty")
        if len(text.encode()) > 65536:
            raise HubiError("Message is longer than 64 KiB")
        if any((ord(c) < 32 and c not in "\n\t") or 127 <= ord(c) < 160 for c in text):
            raise HubiError("Message contains control characters")
        if kind == "codex":
            # An update may be closing or starting it: the message waits, never gets lost in between.
            from .codex_update import start_lock
            with start_lock(self.c):
                return self._send(kind, repo, instance, text, enter, ready)
        return self._send(kind, repo, instance, text, enter, ready)

    def _send(self, kind, repo, instance, text, enter, ready):
        w = self.pane(kind, repo, instance)
        # One sender per session from paste to Enter: two messages sent at the
        # same moment would otherwise merge into one. Not the lifecycle lock.
        with self.store.lock(hashlib.sha256(("send:"+w.record.key).encode()).hexdigest()[:20]):
            w = self.pane(kind, repo, instance)
            pane = w.session.pane
            # A scrolled-back pane (copy mode) takes the paste without paste
            # markers, so each newline acts as Enter, and it swallows the Enter.
            if self.tmux.in_mode(pane):
                raise Unavailable("Session is scrolled back (copy mode); retry shortly")
            # Sessions driven by tools are rarely left or stopped through Hubi:
            # note the conversation here too, so a crash or reboot resumes it.
            self.capture_conversations([w])
            # Enter in a dialog would choose for the owner.
            if kind == "claude" and self.asking([w]):
                raise NotReady("The session's input is not empty or a dialog is open; nothing sent")
            if ready and not ready(*self.tmux.screen(pane)):
                raise NotReady("The session's input is not empty or a dialog is open; nothing sent")
            self.tmux.paste(pane, text)
            if enter:
                # Let the agent take the paste in before the key that submits it.
                time.sleep(self.c.send_enter_delay)
                try:
                    if self.tmux.in_mode(pane):
                        raise HubiError("Message pasted but not submitted: the session was scrolled back")
                    self.tmux.command("send-keys", "-t", pane, "Enter")
                except HubiError as e:
                    raise Pasted(str(e)) from e
        return w

    def notice(self, text):
        """A progress note while a command waits (the menu shows its own)."""
        print(text, file=sys.stderr, flush=True)

    def start(self, kind, repo, instance="primary", resume=False, *, update_lock=True, restoring=False):
        """update_lock=False: only for the update itself, which holds that lock."""
        if kind == "codex" and update_lock:
            # A Codex update replaces the program Codex runs from; a start waits
            # for it instead of failing with a missing program (codex_update).
            from .codex_update import WAIT_NOTICE, start_lock
            with start_lock(self.c, on_wait=lambda: self.notice(WAIT_NOTICE)):
                return self._start(kind, repo, instance, resume, restoring=restoring)
        return self._start(kind, repo, instance, resume, restoring=restoring)

    def _started(self, r, conversation=None):
        if r.phase == "launching":
            # The worker journals scope ownership just before exec.
            settle = time.monotonic()+.075
            while True:
                if self.find(r.id, health_check=False).state not in (State.RUNNING, State.ATTACHED):
                    raise HubiError(f"Workload failed or EXITED during startup; inspect/stop {r.id}")
                if time.monotonic() >= settle:
                    break
                time.sleep(.01)
            if conversation:
                self.store.bind_conversation(r, conversation)
            r.phase = phase_transition(r.phase, "ready")
            self.store.save(r)
            self.tmux.metadata(r)
        # Back after a host restart; a broken list never fails a start.
        try:
            autostart.want(self, r)
        except (OSError, HubiError) as e:
            logging.getLogger("hubi6").warning("restore list not updated: %s", e)
        return r

    def _start(self, kind, repo, instance="primary", resume=False, *, restoring=False):
        if repo is None and kind != "terminal":
            # Only a plain shell may default to the home workspace; an agent there
            # acts on the whole home directory, so it needs an explicit ~.
            raise HubiError("An agent needs an explicit repository or ~")
        ref = self.git.resolve(repo)
        key = key_id(kind, ref.path, instance)
        argv = list(self.c.agents[kind])
        if resume and kind == "terminal":
            raise HubiError("A terminal has no conversation to resume")
        executable = shutil.which(argv[0])
        if not executable:
            raise HubiError(f"Agent executable unavailable: {argv[0]}")
        argv[0] = executable
        mask = launcher_umask()
        ref = pin_workspace(ref)
        workspace_lock = hashlib.sha256(f"{kind}:{instance}:{ref.workspace_id}:{ref.device}:{ref.inode}".encode()).hexdigest()[:20]
        # Two Claude sessions of different repositories can make the same name
        # ("a"+"b-c", "a-b"+"c"); the name's own lock, held until the record is
        # saved, keeps two simultaneous starts from both taking it.
        name_lock = contextlib.nullcontext()
        if kind == "claude":
            from .role_hook import session_name
            name = session_name(ref.path, display_name(instance), self.c.home)
            name_lock = self.store.lock(hashlib.sha256(("claude-name:"+name).encode()).hexdigest()[:20])
        with self.store.lock(workspace_lock), name_lock, self.store.lock(key):
            if restoring and key not in autostart.load(self.c):
                return None
            s = self.preflight()
            for w in s.workloads:
                old = w.record
                if (old.key != key and old.kind == kind and old.instance == instance and
                    old.repo.workspace_id == ref.workspace_id and
                    (old.repo.device, old.repo.inode) == (ref.device, ref.inode)):
                    raise HubiError(f"Moved workspace already has a workload: {old.id}; stop it before starting here")
            same = [w for w in s.workloads if w.record.key == key]
            for w in same:
                if health(w.record.repo) == RepoHealth.REPLACED:
                    raise HubiError("Previous checkout still has a workload; stop it by ID")
                if w.state in (State.RUNNING, State.ATTACHED) and (w.record.phase != "launching" or w.record.invocation):
                    return self._started(w.record)
                if w.state == State.EXITED:
                    raise HubiError(f"Workload EXITED: {w.record.id}; stop/reconcile it before creating a new generation")
                if w.state == State.ORPHANED:
                    raise HubiError("Orphan requires explicit stop/reconcile by ID")
                if w.record.phase in ("prepared", "launching"):
                    # A respawned worker finishes without the launcher. Give that
                    # generation its bounded startup period before cancelling it.
                    limit = time.monotonic()+max(0, 5-(time.time()-w.record.created))
                    while time.monotonic() < limit:
                        updated = self.find(w.record.id, health_check=False)
                        if updated.state in (State.RUNNING, State.ATTACHED) and updated.record.invocation:
                            return self._started(updated.record)
                        if updated.unit and updated.unit.live and updated.state not in (State.RUNNING, State.ATTACHED):
                            raise HubiError("Start in progress; retry shortly")
                        if updated.session and updated.session.dead:
                            break
                        time.sleep(0.03)
                    self._stop(w.record, expected=w.record.generation, repair=True)
                elif w.state == State.STOPPED:
                    self.store.remove(w.record)
                else:
                    raise HubiError("Inconsistent workload; use reconcile by ID")
            # Each session name owns one conversation, and resume returns to
            # exactly that one, never a list choice that could land in another
            # name's session.
            conversation, previous = None, None
            if kind == "claude":
                # A new Claude conversation gets a fixed ID up front.
                bound = self.store.conversation(key) if resume else None
                if resume and bound and self.transcript_exists(bound):
                    argv += ["--resume", bound]
                elif resume and bound is None:
                    argv += ["--resume"]               # nothing saved for this name yet: Claude's own list
                else:                                  # new, or saved but never written to
                    previous = self.store.previous_conversation(key)      # the role hook says where it is
                    conversation = str(uuid.uuid4())
                    argv += ["--session-id", conversation]
            elif kind == "codex" and resume:
                # Codex picks its own ID at the first input; Hubi learns it from
                # the file Codex writes (capture_conversations). With nothing
                # saved, or the saved file gone, Codex shows its own list.
                bound = self.store.conversation(key)
                argv += ["resume", bound] if bound and self.codex_transcript_exists(bound) else ["resume"]
            elif kind == "codex":
                # A new conversation replaces the saved one at once, as for
                # Claude. Its ID comes later; if Codex ends before Hubi notes it
                # (/exit, a crash), resume shows the list, never an older one.
                self.store.unbind_conversation(key)
            if kind == "claude":
                # Before the conversation flags, which stay last.
                base = len(self.c.agents[kind])
                argv[base:base] = self.claude_identity(ref.path, instance, key, s.workloads, previous)
            self.git.validate(ref)  # immediately before creation, under the identity lock
            # Garbage-collect only journals with proven absence of both objects,
            # under this exact lifecycle lock. Reads merely hide such journals.
            records, _ = self.store.all()
            visible = {w.record.id for w in s.workloads}
            if s.tmux_known and s.systemd_known:
                for old in records.values():
                    if old.key == key and old.id not in visible:
                        self.store.remove(old)
            r = Record(self.c.runtime_id, os.getuid(), kind, instance, key, uuid.uuid4().hex[:16], ref)
            self.store.save(r)
            payload = self.c.runtime/(r.id+".payload")
            # One-use 0600 envelope. Secrets never enter argv, tmux options, logs,
            # systemd environment properties or persistent workload metadata.
            # The session gets its launcher's umask, not the service's 0077.
            environment = {k: os.environ[k] for k in ALLOW_ENV+LOCALE_ENV if k in os.environ}
            atomic_json(payload, {"argv": argv, "env": environment, "umask": mask})
            self.tmux.create(r)
            self.store.save(r)
            self.git.validate(ref)
            r.phase = phase_transition(r.phase, "launch")
            self.store.save(r)
            worker = Path(__file__).with_name("worker.py").resolve()
            self.tmux.launch(r, [sys.executable, str(worker), "scope", str(self.store.path(r)), str(payload)])
            end = time.monotonic()+5
            while time.monotonic() < end:
                r = self.store.load(self.store.path(r))
                if r.invocation:
                    return self._started(r, conversation)
                sessions, known, *_ = self.tmux.inventory()
                if known and sessions.get(r.session) and sessions[r.session].dead:
                    raise HubiError(f"Workload startup failed; inspect {r.id}")
                time.sleep(0.025)
            raise HubiError(f"Start acknowledgement timed out; workload remains inspectable: {r.id}")

    def claude_identity(self, repo, instance, key, workloads, previous=None):
        """Claude Code flags that give a Hubi session its name, role hook, light settings and Remote Control.

        The name is the address other sessions use with SendMessage, so two live
        sessions may never share it: repo "a" with name "b-c" and repo "a-b" with
        name "c" both make "a-b-c". The flags survive Claude's own in-place
        restart (tested on 2.1.357 -> 2.1.358): --settings stays in its argv and
        the name stays in the transcript."""
        from . import light, search
        from .role_hook import session_name
        name = session_name(repo, display_name(instance), self.c.home)
        settings = light.settings(self.c.config_base, repo)
        flags = light.flags(self.c.config_base, name)
        if self.c.claude_names or self.c.claude_remote_control:
            for w in workloads:
                old = w.record
                if (old.kind == "claude" and old.key != key and w.state not in (State.STOPPED,) and
                        session_name(old.repo.path, display_name(old.instance), self.c.home) == name):
                    raise HubiError(f"Claude session name {name} is taken by {old.repo.path} ({display_name(old.instance)}); choose another session name")
        if self.c.claude_names:
            flags += ["--name", name]
        if self.c.claude_role_hook:
            hook = Path(__file__).with_name("role_hook.py").resolve()
            # -I: nothing from the session's directory or PYTHONPATH; the roles
            # folder as an argument, since XDG_CONFIG_HOME does not reach the session.
            command = shlex.join([sys.executable, "-I", str(hook), "--roles", str(self.c.config_base/"roles"),
                                  "--bind", str(self.c.conversations/(key+".json")),
                                  "--summary", str(self.c.state_base/"summaries"/(key+".md")),
                                  *(["--previous", previous] if previous else []),
                                  *(["--search", "on"] if search.enabled(self.c) else [])])
            hooks = {event: [{"hooks": [{"type": "command", "command": command}]}]
                     for event in ("SessionStart", "PostCompact")}
            # Exit 2 there means "do not compact": a missing script must not make a conversation grow to the end.
            hooks["PreCompact"] = [{"hooks": [{"type": "command", "command": command+" || :"}]}]
            if (self.c.config_base/"ntfy.toml").exists():
                # async: the phone is told while the dialog is already on the screen.
                # It may wait until the owner stops typing (notify.unanswered).
                push = {"type": "command", "async": True, "timeout": 900, "command": shlex.join(
                    [sys.executable, "-I", str(Path(__file__).with_name("notify.py").resolve()),
                     "--config", str(self.c.config_base), "--state", str(self.c.state_base)])}
                hooks["PreToolUse"] = [{"matcher": "AskUserQuestion", "hooks": [push]}]
                hooks["Notification"] = [{"matcher": "permission_prompt|elicitation_dialog", "hooks": [push]}]
            settings["hooks"] = hooks
        if settings:
            flags += ["--settings", json.dumps(settings, separators=(",", ":"))]
        if self.c.claude_remote_control:
            flags += ["--remote-control", name]
        return flags

    def transcript_exists(self, conversation):
        """Whether Claude has written this conversation (it does so on the first message)."""
        base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or self.c.home/".claude")/"projects"
        return any(base.glob("*/"+conversation+".jsonl"))

    def codex_transcript_exists(self, conversation):
        """Whether Codex has this conversation on disk (it writes one from the first input on)."""
        return any((self.c.home/".codex/sessions").glob(f"*/*/*/rollout-*-{conversation}.jsonl"))

    def claude_conversation(self, w):
        """The conversation a running Claude shows now, or None.

        /clear, or a choice from Claude's /resume list, moves a session to
        another conversation ID. Claude names it in ~/.claude/sessions/<pid>.json,
        an undocumented file; anything missing or odd means "unknown".
        """
        data = self.claude_session(w)
        conversation = data.get("sessionId")
        if not isinstance(conversation, str) or not UUID.fullmatch(conversation):
            return None
        return conversation if self.transcript_exists(conversation) else None

    def claude_session(self, w):
        """Claude's own file for this session's process, {} when absent or not this session's."""
        s = w.session
        if not s or s.pid <= 0:
            return {}
        base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or self.c.home/".claude")
        try:
            data = json.loads((base/"sessions"/f"{s.pid}.json").read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("pid") != s.pid or data.get("cwd") != w.record.repo.path:
            return {}
        return data

    def claude_statuses(self, workloads):
        """{ID: Claude's own status (idle, busy, waiting, …)} of live Claude sessions that report one."""
        out = {}
        for w in workloads:
            try:
                status = self.claude_session(w).get("status") if (
                    w.record.kind == "claude" and w.state in (State.RUNNING, State.ATTACHED)) else None
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            if isinstance(status, str) and status:
                out[w.record.id] = status
        return out

    def asking(self, workloads):
        """IDs of live Claude sessions that wait on a choice of the owner (a dialog, e.g. how to resume)."""
        return {k for k, status in self.claude_statuses(workloads).items() if status == "waiting"}

    def codex_conversation(self, w):
        """The conversation a running Codex writes to now, or None."""
        found = self._codex_open(w)
        return found[1] if found else None

    def conversation_now(self, w):
        """The conversation a running agent is in now, None when it cannot be told."""
        found = self.claude_session(w).get("sessionId") if w.record.kind == "claude" else self.codex_conversation(w)
        return found if isinstance(found, str) and UUID.fullmatch(found) else None

    def conversation_file(self, w, conversation):
        """Where the agent keeps that conversation, or None."""
        if w.record.kind == "codex":
            return self.codex_file(w)
        base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or self.c.home/".claude")/"projects"
        return next((str(p) for p in base.glob("*/"+conversation+".jsonl")), None)

    def codex_file(self, w):
        """The path of the conversation file a running Codex writes to now, or None."""
        found = self._codex_open(w)
        return found[0] if found else self.codex_saved_file(w)

    def codex_saved_file(self, w):
        """The file of the conversation Hubi resumed this Codex in, or None: Codex may
        open it only at the first message. A new conversation drops the binding at its start."""
        try:
            conversation = self.store.conversation(w.record.key)
        except HubiError:
            return None                                # one damaged binding must not end the look at every Codex
        found = list((self.c.home/".codex/sessions").glob(f"*/*/*/rollout-*-{conversation}.jsonl")) if conversation else []
        return str(found[0]) if len(found) == 1 else None

    def _codex_open(self, w):
        """(path, ID) of the conversation a running Codex writes to now, or None.

        Codex keeps every conversation file of its run open (after /new the
        old one too), so the one written last counts. Only processes of this
        session's own scope are read, never another session's Codex.
        """
        if not w.unit or not w.unit.cgroup.endswith("/"+w.record.scope):
            return None
        files = set()
        for procs in (Path("/sys/fs/cgroup")/w.unit.cgroup.lstrip("/")).rglob("cgroup.procs"):
            try:
                pids = procs.read_text().split()
            except OSError:
                continue
            for pid in pids:
                try:
                    fds = os.listdir(f"/proc/{pid}/fd")
                except OSError:
                    continue
                for fd in fds:
                    try:
                        files.add(os.readlink(f"/proc/{pid}/fd/{fd}"))
                    except OSError:
                        pass
        return newest_codex_file(files, os.path.realpath(self.c.home/".codex/sessions"), w.record.repo.path)

    def capture_conversations(self, workloads=None):
        """Re-bind running agent sessions to the conversation each one shows now.

        Anything missing, odd or not yet written leaves the saved binding as it
        is. Never raises; it must not block attach, send or stop.
        """
        try:
            # One conversation, one name: two names resuming one conversation
            # would run two agents on it.
            owners = {b["conversation"]: key_id(b["kind"], b["repo"], b["instance"]) for b in self.store.bindings()}
            workloads = self.runtime_snapshot().workloads if workloads is None else workloads
        except (HubiError, OSError, ValueError, TypeError, AttributeError):
            return
        for w in workloads:
            try:
                if w.state not in (State.RUNNING, State.ATTACHED):
                    continue
                began = time.time()
                if w.record.kind == "claude":
                    conversation = self.claude_conversation(w)
                elif w.record.kind == "codex":
                    conversation = self.codex_conversation(w)
                else:
                    continue
                if not conversation:
                    continue
                try:
                    saved = self.store.binding(w.record.key) or {}
                    if saved.get("conversation") == conversation:
                        continue
                    if saved.get("bound", 0) > began:
                        continue                       # the hook noted a /clear after this read: its word is newer
                except HubiError:
                    pass                               # a damaged binding is replaced by a valid one
                if owners.get(conversation, w.record.key) != w.record.key:
                    continue                           # already another name's conversation
                self.store.bind_conversation(w.record, conversation)
                owners[conversation] = w.record.key
            except (HubiError, OSError, ValueError, TypeError, AttributeError):
                continue                               # an odd agent file never blocks stop or send

    def resumable(self, kind, path):
        """Session names in one repository that have a saved conversation, newest first."""
        return [b["instance"] for b in self.store.bindings() if b["kind"] == kind and b["repo"] == path]

    def _stop(self, r, *, expected, repair=False, initial=None, manual=False):
        if expected != r.generation:
            raise HubiError("Workload generation changed; stale confirmation refused")
        initial = initial or self.runtime_snapshot()
        if not initial.systemd_known:
            raise HubiError("Systemd state UNKNOWN; stop refused")
        if initial.tmux_known:
            self.anchored(initial)
            self.tmux.enforce()
        elif initial.service and initial.service.active not in ("inactive", "failed"):
            raise HubiError("tmux ownership UNKNOWN; stop refused")
        if manual:
            # Persist the user's intent before signalling the scope or deleting its receipt.
            try:
                autostart.forget(self, [r.key], stopping=lambda: False)
            except (OSError, HubiError) as e:
                logging.getLogger("hubi6").warning("restore list not updated: %s", e)
        atomic_json(self.c.runtime/(r.id+".cancel"), {"generation": r.generation})
        u = self.systemd.unit(r.scope)
        # Worker and systemd-run may still be crossing into the scope. It checks
        # cancellation before and after scope creation, before invoking the agent.
        if r.phase in ("prepared", "launching") and not u.live:
            if initial.tmux_known:
                self.tmux.remove(r, repair=repair)
            end = time.monotonic()+0.3
            while time.monotonic() < end:
                u = self.systemd.unit(r.scope)
                if u.live:
                    break
                time.sleep(0.025)
        invocation = r.invocation
        if u.live and not invocation:
            if not self.systemd.owns_description(r, u.description):
                raise HubiError("Cannot recover scope ownership")
            invocation = u.invocation
        if u.live:
            first = ("HUP", self.c.terminal_hup_grace) if r.kind == "terminal" else ("INT", self.c.agent_int_grace)
            term_grace = self.c.terminal_term_grace if r.kind == "terminal" else self.c.agent_term_grace
            for sig, grace in (first, ("TERM", term_grace), ("KILL", self.c.kill_grace)):
                self.systemd.kill(r, invocation, sig)
                end = time.monotonic()+grace
                while time.monotonic() < end:
                    u = self.systemd.verify_scope(r, invocation)
                    if not u.live:
                        break
                    time.sleep(0.025)
                if not u.live:
                    break
            if u.live:
                raise HubiError("Scope did not stop; keeping metadata and session")
        sessions, known, *_ = self.tmux.inventory()
        if not known and initial.tmux_known:
            raise HubiError("Cannot confirm session cleanup; keeping receipt")
        if r.session in sessions:
            if sessions[r.session].panes != 1:
                raise HubiError("Remove manually created extra panes before stopping this session")
            self.tmux.remove(r, repair=repair)
        if self.systemd.unit(r.scope).live:
            raise HubiError("Scope reappeared; preserving receipt")
        self.store.remove(r)

    def stop(self, identity, expected=None, repair=False, *, after_exit=False):
        selected = self.find(identity, health_check=False)
        r = selected.record
        with self.store.lock(r.key):
            snapshot = self.runtime_snapshot()
            current = self.find(r.id, snapshot, health_check=False)
            if expected and expected != current.record.generation:
                raise HubiError("Workload generation changed; stale confirmation refused")
            if not repair and current.state == State.UNKNOWN:
                raise HubiError("State UNKNOWN; inspect/reconcile before stop")
            if current.session and current.session.panes != 1:
                if not repair:
                    raise HubiError("Extra panes require explicit reconcile before stop")
                self.anchored()
                # Recover immutable primary pane from the live scope receipt if
                # session metadata was damaged. Verify generation before repair.
                unit = self.systemd.unit(r.scope)
                description = unit.description
                receipt = r
                if unit.live:
                    try:
                        receipt = Record.decode(unit.description.split(":", 3)[3], self.c.runtime_id, os.getuid())
                    except (HubiError, IndexError) as e:
                        raise HubiError("Cannot verify scope receipt for pane repair") from e
                    if (receipt.id != r.id or receipt.session != r.session or receipt.scope != unit.name or
                        not self.systemd.owns_description(r, unit.description)):
                        raise HubiError("Scope receipt does not match the exact repair generation")
                # Empty session/journal invocation can be recovered only after
                # decoding the exact scope receipt, then rechecking live identity.
                unit = self.systemd.verify_scope(r, r.invocation or unit.invocation)
                if unit.live and unit.description != description:
                    raise HubiError("Scope receipt changed during pane repair")
                self.tmux.repair_panes(receipt)
                if unit.live:
                    receipt.invocation, receipt.phase = unit.invocation, "running"
                self.store.save(receipt)
                return  # explicit pane repair preserves the verified primary workload
            self.capture_conversations([current])       # the conversation it shows now, before it ends
            self._stop(current.record, expected=expected or r.generation, repair=repair, initial=snapshot,
                       manual=not after_exit)
            if after_exit:
                try:
                    autostart.forget(self, [r.key], generations={r.key: r.generation})
                except (OSError, HubiError) as e:
                    logging.getLogger("hubi6").warning("restore list not updated: %s", e)

    def reap_clean_exit(self, identity):
        """Remove one generation whose primary process already ended by itself.

        Nothing is signalled: the scope is gone and only the retained dead pane
        and its journal remain. An agent is removed only after status 0; a failed
        agent stays EXITED so its output stays inspectable (contract 19). A
        terminal is removed after any exit status, because `exit` in a shell
        carries the status of the last command and is still the user's own way
        out. A signalled exit (killed, crashed) always stays. Returns the reaped
        workload, or None.
        """
        try:
            w = self.find(identity, health_check=False)
        except HubiError:
            return None
        s = w.session
        if not autostart.clean_exit(w) or not s.dead or s.attached or s.panes != 1 or (w.unit and w.unit.live):
            return None
        self.stop(w.record.id, expected=w.record.generation, after_exit=True)
        return w

    def open(self, kind, repo, instance="primary", resume=False, mode="normal"):
        """Start the workload if needed, attach, and tidy up after a clean exit."""
        record = self.start(kind, repo, instance, resume)
        code = self.attach(record.id, mode)
        self.reap_clean_exit(record.id)
        return code

    def attach(self, identity, mode="normal"):
        if os.environ.get("HUBI6_ACTIVE"):
            raise HubiError("Attach from inside a Hubi workload is refused; detach first")
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise HubiError("Attach requires a terminal")
        selected = self.find(identity, health_check=False)
        with self.store.lock(selected.record.key):
            snapshot = self.anchored()
            self.tmux.enforce()
            w = self.find(selected.record.id, snapshot, health_check=False)
            if "attach" not in actions(w.state):
                raise HubiError("Workload cannot be attached in its current state")
            if mode == "normal" and w.session.attached:
                raise HubiError("Workload already has clients; select --mode view/shared/takeover")
        # Never hold a lifecycle lock for the lifetime of a tmux client. Exact
        # generation names make concurrent stop/start safe; tmux -N fails closed.
        code = self.tmux.attach(w.record, mode)
        # Back from the session (Ctrl-b ) may have visited others): note any /clear.
        self.capture_conversations()
        return code
