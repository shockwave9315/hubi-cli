import os
from pathlib import Path
import re
import shlex
import sys

from ..core.model import HubiError, Record, Session, display, tmux_format
from ..i18n import name_pl, place


KIND_ICON = {"claude": "\u2733", "codex": ">_", "terminal": "$"}
# One status-bar colour per workload type: the bar itself says where you are.
KIND_STYLE = {"claude": "bg=colour209,fg=colour232", "codex": "bg=colour79,fg=colour232",
              "terminal": "bg=colour75,fg=colour232"}


NEW_PANE_HINT = "Nową sesję uruchom z menu Hubi: Ctrl-b d"


def label(record):
    """Human status-line label. Presentation only; never an identity.

    Repository names are external text: control characters are escaped and '#'
    is replaced, because tmux draws '#[...]' found in an expanded option as a
    style directive.
    """
    name = display(place(record.repo)).replace("#", "\u266f")
    return f"{KIND_ICON.get(record.kind, '?')} {record.kind}/{name_pl(record.instance)} \u00b7 {name}"[:60]


FORMAT = "P\t#{session_name}\t#{session_id}\t#{pane_id}\t#{pane_dead}\t#{pane_pid}\t#{session_attached}\t#{@hubi6}\t#{pane_dead_status}\t#{pane_dead_signal}"


class Tmux:
    def __init__(self, config, runner):
        self.c, self.r = config, runner
        self.other_runtime_sessions = set()

    def command(self, *args, **kw):
        return self.r.run(["tmux", "-N", "-S", str(self.c.socket), *args], **kw)

    def inventory(self):
        self.other_runtime_sessions.clear()
        p = self.command("display-message", "-p", "H\t#{pid}\t#{exit-empty}", ";",
                         "list-panes", "-a", "-F", FORMAT, check=False)
        sessions, errors, pid, exit_empty = {}, [], 0, "unknown"
        if p.returncode and not (p.stderr.strip() == "no current target" and p.stdout.startswith("H\t")):
            return sessions, False, pid, exit_empty, ["tmux unavailable"]
        for line in p.stdout.splitlines():
            fields = line.split("\t")
            if fields[0] == "H" and len(fields) == 3:
                try:
                    pid = int(fields[1])
                    exit_empty = fields[2]
                except ValueError:
                    errors.append("Invalid tmux server identity")
            elif fields[0] == "P" and len(fields) == 10:
                _, name, sid, pane, dead, process, attached, meta, status, exit_signal = fields
                if not name.startswith("hubi6-"+self.c.runtime_id+"-"):
                    match = re.match(r"hubi6-([a-f0-9]{20})-", name)
                    if match:
                        try:
                            receipt = Record.decode(meta, match[1], os.getuid())
                            if receipt.session == name and receipt.pane == pane and re.fullmatch(r"\$[0-9]+", sid) and dead in ("0", "1"):
                                self.other_runtime_sessions.add(name)
                        except HubiError:
                            pass
                    continue
                try:
                    if not re.fullmatch(r"\$[0-9]+", sid) or not re.fullmatch(r"%[0-9]+", pane) or dead not in ("0", "1"):
                        raise ValueError()
                    s = Session(name, sid, pane, dead == "1", int(process), int(attached), meta)
                    s.exit_status = int(status) if status else None
                    s.exit_signal = exit_signal
                    try:
                        s.cwd = os.readlink(f"/proc/{s.pid}/cwd")
                    except OSError:
                        pass
                    if name in sessions:
                        old = sessions[name]
                        s.panes = old.panes+1
                        try:
                            primary = Record.decode(meta, self.c.runtime_id, os.getuid()).pane
                        except HubiError:
                            primary = old.pane
                        if old.pane == primary:
                            old.panes = s.panes
                            continue
                    sessions[name] = s
                except ValueError:
                    errors.append("Malformed tmux pane inventory")
            else:
                errors.append("Malformed tmux inventory row")
        return sessions, bool(pid) and not errors, pid, exit_empty, errors

    def enforce(self):
        # Guard later option changes. Restart=always also covers empty-server
        # exit during a source-file; every creation preflight resets the option.
        self.command("set-option", "-g", "exit-empty", "off", ";", "set-hook", "-g", "after-set-option[900]",
                     "set-option -g exit-empty off", ";", "set-option", "-g", "update-environment", "", ";",
                     "bind-key", "c", "display-message", NEW_PANE_HINT, ";",
                     "bind-key", "%", "display-message", NEW_PANE_HINT, ";",
                     "bind-key", '"', "display-message", NEW_PANE_HINT, ";",
                     "unbind-key", "<", ";", "unbind-key", ">", ";",
                     # suspend-client would stop a client its launcher waits for:
                     # under SSH autologin nothing can resume it from the keyboard.
                     "unbind-key", "C-z", ";",
                     "unbind-key", "-T", "root", "MouseDown3Pane", ";",
                     "unbind-key", "-T", "root", "MouseDown3StatusRight")

    def titles(self):
        """Best-effort pane titles and foreground commands for display.

        Deliberately separate from inventory(): titles are written by the agent
        itself, so they must never reach ownership or state decisions, and a
        strange title can at worst blank one cosmetic field.
        """
        try:
            p = self.command("list-panes", "-a", "-F", "#{session_name}\t#{pane_current_command}\t#{pane_title}",
                             check=False)
        except HubiError:
            return {}
        prefix, result = "hubi6-"+self.c.runtime_id+"-", {}
        if p.returncode:
            return result
        for line in p.stdout.splitlines():
            fields = line.split("\t", 2)
            if len(fields) == 3 and fields[0].startswith(prefix):
                result.setdefault(fields[0], (fields[1], fields[2]))
        return result

    def repair_panes(self, record):
        """Explicit repair, authorized only by a verified primary-pane receipt."""
        def panes():
            p = self.command("list-panes", "-s", "-t", "="+record.session+":", "-F",
                             "#{session_name}\t#{pane_id}")
            rows = [line.split("\t") for line in p.stdout.splitlines()]
            if (not rows or any(len(row) != 2 or row[0] != record.session or
                                not re.fullmatch(r"%[0-9]+", row[1]) for row in rows) or
                record.pane not in [row[1] for row in rows]):
                raise HubiError("Cannot verify primary pane/session for repair")
            return [row[1] for row in rows]
        for pane in panes():
            if pane != record.pane and pane in panes():
                self.command("kill-pane", "-t", pane)
        self.metadata(record)

    def create(self, record):
        # No repo text is ever a command. -c is a tmux format, hence explicit # escaping.
        p = self.command("new-session", "-d", "-s", record.session, "-c", tmux_format(record.repo.path),
                         "-P", "-F", "#{pane_id}", "--", "/usr/bin/sleep", "infinity")
        pane = p.stdout.strip()
        if not re.fullmatch(r"%[0-9]+", pane):
            raise HubiError("tmux returned an invalid pane identity")
        record.pane = pane
        self.metadata(record)

    def metadata(self, record):
        # set-option resolves -t as a window/pane target, unlike kill-session's
        # exact-name grammar. Numeric pane IDs are exact and never reused.
        # The session name is hexadecimal by construction (core.model.names), so
        # it is safe inside the hook command. When the primary process ends, the
        # dead pane is kept for its exit status but every client is returned to
        # its launcher instead of being left on "Pane is dead". The guard matters:
        # without a client, detach-client fails with "no current client", and
        # tmux parks that error in the pane as a view-mode message which then
        # swallows the next client's keystrokes.
        worker = Path(__file__).resolve().parents[1]/"worker.py"
        receipt = self.c.records/(record.id+".json")
        payload = self.c.runtime/(record.id+".payload")
        exit_command = tmux_format(shlex.join([sys.executable, "-B", str(worker), "pane-exit", str(receipt), str(payload)]))
        exit_command += " '#{pane_dead_status}' '#{pane_dead_signal}'"
        # set-hook parses a tmux command, then run-shell expands formats and starts the shell.
        quoted = exit_command.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
        self.command("set-option", "-t", record.pane, "@hubi6", record.encoded(), ";",
                     "set-option", "-w", "-t", record.pane, "remain-on-exit", "on", ";",
                     "set-option", "-w", "-t", record.pane, "window-size", "latest", ";",
                     "set-option", "-t", record.pane, "@hubi6-label", label(record), ";",
                     "set-option", "-t", record.pane, "status-style", KIND_STYLE.get(record.kind, "default"), ";",
                     "set-hook", "-p", "-t", record.pane, "pane-died[0]",
                     f'run-shell -t {record.pane} "{quoted}"', ";",
                     "set-hook", "-p", "-t", record.pane, "pane-died[1]",
                     "if -F '#{session_attached}' 'detach-client -s ="+record.session+"'")

    def in_mode(self, pane):
        """True while the pane shows copy mode or another mode instead of its program."""
        if not re.fullmatch(r"%[0-9]+", pane):
            raise HubiError("tmux returned an invalid pane identity")
        value = self.command("display-message", "-p", "-t", pane, "#{pane_in_mode}").stdout.strip()
        if value not in ("0", "1"):
            raise HubiError("Cannot read the pane mode")
        return value == "1"

    def screen(self, pane):
        """(visible text with its SGR codes, cursor column, cursor row) of one exact pane. Read-only."""
        if not re.fullmatch(r"%[0-9]+", pane):
            raise HubiError("tmux returned an invalid pane identity")
        place = self.command("display-message", "-p", "-t", pane, "#{cursor_x} #{cursor_y}").stdout.split()
        if len(place) != 2 or not all(x.isdecimal() for x in place):
            raise HubiError("Cannot read the pane mode")
        return self.command("capture-pane", "-p", "-e", "-t", pane).stdout, int(place[0]), int(place[1])

    def paste(self, pane, text):
        """Paste text into one exact pane as a single bracketed paste.

        The text travels on stdin, never in argv. A uniquely named buffer is
        deleted by the paste itself, or explicitly if the paste fails.
        """
        if not re.fullmatch(r"%[0-9]+", pane):
            raise HubiError("tmux returned an invalid pane identity")
        buffer = "hubi6-send-"+os.urandom(8).hex()
        self.command("load-buffer", "-b", buffer, "-", input=text)
        try:
            self.command("paste-buffer", "-p", "-d", "-b", buffer, "-t", pane)
        except HubiError:
            self.command("delete-buffer", "-b", buffer, check=False)
            raise

    def launch(self, record, argv):
        self.command("respawn-pane", "-k", "-t", record.pane, "-c", tmux_format(record.repo.path), "--", *argv)

    def remove(self, record, *, repair=False):
        sessions, known, *_ = self.inventory()
        if not known:
            # Unavailable service is handled by lifecycle; never create a server.
            raise HubiError("Cannot verify tmux session for removal")
        s = sessions.get(record.session)
        if s is None:
            return
        if not repair:
            check = Record.decode(s.metadata, self.c.runtime_id, os.getuid())
            if check.id != record.id:
                raise HubiError("Session ownership mismatch; use reconcile")
        self.command("kill-session", "-t", "="+record.session)

    def attach(self, record, mode):
        args = ["attach-session"]
        if mode == "view":
            args.append("-r")
        elif mode == "takeover":
            args.append("-d")
        elif mode not in ("normal", "shared"):
            raise HubiError("Unknown attach mode")
        code = self.command(*args, "-t", "="+record.session, interactive=True, check=False).returncode
        return 128-code if code < 0 else code
