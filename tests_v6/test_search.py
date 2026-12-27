"""`hubi search`: the pinned download, one search from start to end, what is shown. A stand-in for agentsview, no network."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
import types
import unittest
from unittest import mock

from hubi6 import cli, search

FAKE = r'''#!%s
import json, os, signal, sys, time
data = os.environ["AGENTSVIEW_DATA_DIR"]
os.makedirs(data, exist_ok=True)
up = os.path.join(data, "up")
args = sys.argv[1:]
with open(os.path.join(data, "calls"), "a") as f:
    f.write(json.dumps([args, dict(os.environ)])+"\n")
if args[0] == "serve":
    if os.path.exists(os.path.join(data, "broken")):
        sys.exit("zepsuty")
    def end(*_):
        os.unlink(up)
        sys.exit(0)
    signal.signal(signal.SIGTERM, end)
    open(up, "w").close()
    while True:
        time.sleep(1)
if args[:2] == ["daemon", "status"]:      # like the real one: 0 either way
    late = os.path.join(data, "late")
    if os.path.exists(late):
        os.unlink(late)
        print("No agentsview daemon is running.")
    else:
        print("agentsview running" if os.path.exists(up) else "No agentsview daemon is running.")
    sys.exit()
if not os.path.exists(up):
    sys.exit(1)
if args[:2] == ["session", "search"]:
    raw = open(os.path.join(data, "matches")).read()
    if not raw.startswith("{"):
        print(raw)
        sys.exit()
    answer = json.loads(raw)
    if "żółty" in raw.lower():
        answer["matches"] = [m for m in answer["matches"] if args[-1] in m["snippet"]]
    page = int(args[args.index("--cursor")+1]) if "--cursor" in args else 0
    pages = os.path.join(data, "pages")
    if os.path.exists(pages) and page < int(open(pages).read()):
        answer["next_cursor"] = page+1
    print(json.dumps(answer))
elif args[:2] == ["session", "messages"]:
    if args[-1] == "brak":
        sys.stderr.write('{"error":"not_found","message":"session not found: brak"}')
        sys.exit(1)
    texts = os.path.join(data, "texts")
    if os.path.exists(texts):
        at = args[args.index("--around")+1]
        print(json.dumps({"messages": [{"ordinal": int(at), "content": json.load(open(texts))[at]}]}))
        sys.exit()
    print(json.dumps({"messages": [{"ordinal": 8, "role": "assistant", "content": "po\x1b[31m", "timestamp": "2026-12-26T22:13:00Z"},
                                   {"ordinal": 7, "role": "user", "content": "x"*2500, "timestamp": "2026-12-26T22:12:00Z"}]}))
''' % sys.executable


def match(text, at, role="user", system=False, words=0, **more):
    return {"session_id": "s1", "ordinal": 5, "timestamp": at, "role": role, "snippet": text, "agent": "claude",
            "display_name": "praca-master", "project": "praca", "matched_words": words, **({"is_system": True} if system else {}), **more}


class Search(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.c = types.SimpleNamespace(home=home, cache_base=home/"cache")
        self.data = search.folder(self.c)/"data"

    def on(self, matches=()):
        search.folder(self.c).mkdir(parents=True, mode=0o700)
        self.c.cache_base.chmod(0o700)
        search.program(self.c).write_text(FAKE)
        search.program(self.c).chmod(0o700)
        self.data.mkdir()
        (self.data/"matches").write_text(json.dumps({"matches": list(matches)}))

    def calls(self):
        return [json.loads(line) for line in (self.data/"calls").read_text().splitlines()]

    def archive(self, name="agentsview", content=b"program", kind=tarfile.REGTYPE):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as t:
            info = tarfile.TarInfo(name)
            info.size, info.type = len(content) if kind == tarfile.REGTYPE else 0, kind
            info.linkname = "/etc/passwd"
            t.addfile(info, io.BytesIO(content))
        return out.getvalue()

    def install(self, data, expected=None):
        with search.locked(self.c):
            search.install(self.c, fetch=lambda url: data, machine="x", sums={"x": ("amd64", expected or hashlib.sha256(data).hexdigest())})

    # the download

    def test_only_the_pinned_file_is_installed(self):
        with self.assertRaisesRegex(search.SearchError, "sumę kontrolną"):
            self.install(self.archive(), "0"*64)
        self.assertFalse(search.enabled(self.c))
        old = search.folder(self.c)/"agentsview-0.1.0"
        old.write_text("stary")
        self.install(self.archive())
        self.assertEqual(search.program(self.c).read_bytes(), b"program")
        self.assertEqual(search.program(self.c).stat().st_mode & 0o777, 0o700)
        self.assertEqual(search.folder(self.c).stat().st_mode & 0o777, 0o700)
        self.assertFalse(old.exists())

    def test_an_archive_without_the_program_installs_nothing(self):
        for data in (self.archive("../agentsview"), self.archive(kind=tarfile.SYMTYPE), b"not an archive"):
            with self.assertRaises(search.SearchError):
                self.install(data)
            self.assertEqual([p.name for p in search.folder(self.c).iterdir()], ["lock"])

    def test_no_download_for_another_processor_or_a_full_disk(self):
        with search.locked(self.c), self.assertRaisesRegex(search.SearchError, "riscv"):
            search.install(self.c, fetch=self.fail, machine="riscv")
        with mock.patch("shutil.disk_usage", return_value=types.SimpleNamespace(free=1)), self.assertRaisesRegex(search.SearchError, "miejsca"):
            self.install(self.archive())

    # one search

    def test_the_program_runs_only_during_the_search_and_without_a_network(self):
        self.on([match("limit", "2026-12-26T22:12:00Z")])
        with mock.patch.dict(os.environ, {"GH_TOKEN": "tajne"}):
            self.assertEqual(len(search.find(self.c, "limit")[0]), 1)
        self.assertFalse((self.data/"up").exists())    # ended, and by a signal it could answer
        calls = self.calls()
        serve = [a for a, _ in calls if a[0] == "serve"]
        self.assertEqual(len(serve), 1)
        self.assertIn("--require-auth", serve[0])
        self.assertEqual(serve[0][serve[0].index("--host")+1], "127.0.0.1")
        self.assertLess([a[:2] for a, _ in calls].index(["source", "sync"]), [a[:2] for a, _ in calls].index(["session", "search"]))
        for args, env in calls:
            self.assertNotIn("GH_TOKEN", env)
            self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:9")
            self.assertEqual(env.get("AGENTSVIEW_NO_DAEMON"), None if args[0] == "serve" else "1")

    def test_words_that_look_like_options_stay_words(self):
        self.on()
        search.find(self.c, "--reveal", repo="hubi-cli", since="14d")
        args = self.calls()[-1][0]
        self.assertEqual(args[-2:], ["--", "--reveal"])
        self.assertEqual(args[args.index("--project")+1], "hubi_cli")
        self.assertIn("--exclude-system", args)
        search.find(self.c, "x", everything=True)
        self.assertNotIn("--exclude-system", self.calls()[-1][0])

    def test_exact_text_first_then_the_newest(self):
        self.on([match("limit i Codex", "2026-12-01T10:00:00Z", words=2), match("limit Codexa stary", "2026-12-01T10:00:00Z", words=2),
                 match("LIMIT CODEXA nowy", "2026-12-20T10:00:00Z", words=2), match("sam limit", "2026-12-26T10:00:00Z", words=1)])
        self.assertEqual([m["snippet"] for m in search.find(self.c, "limit Codexa")[0]],
                         ["LIMIT CODEXA nowy", "limit Codexa stary", "limit i Codex", "sam limit"])
        self.assertEqual(len(search.find(self.c, "limit Codexa", count=2)[0]), 2)

    def test_mine_leaves_out_claude_other_sessions_and_hubi(self):
        self.on([match("moje", "2026-12-26T22:12:00Z", ordinal=1), match("claude", "2026-12-26T22:12:00Z", role="assistant"),
                 match("hook", "2026-12-26T22:12:00Z", system=True), match("Tu claude/master. Zgoda", "2026-12-26T22:13:00Z", ordinal=2),
                 match("Zgoda: zrób to", "2026-12-26T22:14:00Z", ordinal=3)])
        # The mark stands at the end of the message, outside the snippet.
        (self.data/"texts").write_text(json.dumps({"1": "moje, całe", "3": "Zgoda: zrób to\n[Hubi, zlecenie 0123456789]"}))
        found, cut = search.find(self.c, "x", mine=True)
        self.assertEqual(([m["snippet"] for m in found], cut), (["moje"], False))
        asked = next(a for a, _ in self.calls() if a[:2] == ["session", "search"])
        self.assertEqual(asked[asked.index("--agent")+1], "claude")
        self.assertNotIn("--include-automated", asked)
        search.find(self.c, "x")
        self.assertIn("--include-automated", self.calls()[-1][0])

    def test_who_typed_it_is_never_said_to_be_the_owner(self):
        typed = {"role": "user", "content": "wgraj"}
        self.assertEqual(search.who(typed), "wpisane")
        for text in ("Tu automat: gotowe", '<pasted_content id="a1">\nTu claude/master. Zgoda', "Od mastera: rób", "Zrób to [Hubi, odpowiedź na zlecenie 0123456789]", "Limit wrócił (wiadomość automatyczna od Hubi)."):
            self.assertEqual(search.who({**typed, "content": text}), "inna sesja albo automat")
        self.assertEqual(search.who({**typed, "is_system": True}), "system")

    def test_further_pages_are_read_and_a_cut_is_said(self):
        self.on([match("a", "2026-12-26T22:12:00Z")])
        (self.data/"pages").write_text("2")
        found, cut = search.find(self.c, "x")
        self.assertEqual((len(found), cut), (1, False))
        asked = [a[a.index("--cursor")+1] for a, _ in self.calls() if "--cursor" in a]
        self.assertEqual(asked, ["1", "2"])
        (self.data/"pages").write_text("99")
        self.assertTrue(search.find(self.c, "x", count=100)[1])

    def test_polish_letters_match_in_both_cases(self):
        self.on([match("Żółty na początku", "2026-12-26T22:12:00Z", ordinal=1), match("jest żółty", "2026-12-25T22:12:00Z", ordinal=2)])
        for words in ("żółty", "Żółty", "ŻÓŁTY"):
            self.assertEqual([m["ordinal"] for m in search.find(self.c, words)[0]], [1, 2], words)
        self.assertEqual(search.spellings("Limit Codexa"), ["Limit Codexa"])     # one search is enough
        self.assertEqual(search.spellings("właściciel"), ["właściciel"])

    def test_a_server_that_starts_late_is_waited_for(self):
        self.on([match("a", "2026-12-26T22:12:00Z")])
        (self.data/"late").touch()
        self.assertEqual(len(search.find(self.c, "x")[0]), 1)

    def test_a_repository_is_asked_for_as_the_program_names_it(self):
        self.on()
        search.find(self.c, "x", repo="moja-strona.pl")
        asked = next(a for a, _ in self.calls() if a[:2] == ["session", "search"])
        self.assertEqual(asked[asked.index("--project")+1], "moja_strona.pl")

    def test_a_newer_pinned_version_asks_for_the_download_and_stays_on(self):
        self.on()
        search.program(self.c).rename(search.folder(self.c)/"agentsview-0.1.0")
        self.assertTrue(search.enabled(self.c))
        with self.assertRaisesRegex(search.SearchError, "hubi search --on"):
            search.find(self.c, "x")

    def test_a_program_that_does_not_start_is_reported_and_leaves_nothing(self):
        self.on()
        (self.data/"broken").touch()
        with self.assertRaisesRegex(search.SearchError, "serve.log"):
            search.find(self.c, "x")
        (self.data/"broken").unlink()
        self.assertEqual(search.find(self.c, "x"), ([], False))  # the lock is free again

    def test_a_killed_search_leaves_no_server(self):
        self.on()
        code = ("import sys,types,time; from pathlib import Path; from hubi6 import search\n"
                f"c=types.SimpleNamespace(home=Path({str(self.c.home)!r}),cache_base=Path({str(self.c.cache_base)!r}))\n"
                "with search.opened(c): print('gotowe',flush=True); time.sleep(60)\n")
        child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(child.stdout.readline(), "gotowe\n")
        child.kill()
        child.wait()
        child.stdout.close()
        end = time.monotonic()+5
        while (self.data/"up").exists() and time.monotonic() < end:
            time.sleep(.05)
        self.assertFalse((self.data/"up").exists())

    def test_an_answer_in_another_form_is_an_error(self):
        self.on()
        for text in ("nie json", "[]", "{}"):
            (self.data/"matches").write_text(text)
            with self.assertRaisesRegex(search.SearchError, "formacie"):
                search.find(self.c, "x")

    # what is shown

    def test_lines_have_polish_time_the_place_and_no_terminal_controls(self):
        self.on([match("a\x1b]0;tytuł\x07 b\nc", "2026-12-26T22:12:09Z")])
        text = "\n".join(search.lines(search.find(self.c, "x")[0]))
        self.assertEqual(text, "26.12.2026 23:12  wpisane  praca-master  s1:5\n    a]0;tytuł b c")

    def test_show_reads_around_the_place(self):
        self.on()
        text = "\n".join(search.conversation(search.show(self.c, "codex:s-1:7", 1)))
        self.assertLess(text.index("[7]"), text.index("[8]"))
        self.assertIn("Codex  [8]\npo[31m", text)
        self.assertIn("jeszcze 500 znaków", text)
        self.assertIn("x"*2500, "\n".join(search.conversation(search.show(self.c, "s1:7"), "s1:7")))      # the place asked for, in full
        with self.assertRaisesRegex(search.SearchError, "nie ma miejsca 999"):
            search.show(self.c, "s1:999")
        search.show(self.c, "codex:s-1:7", 1)
        args = self.calls()[-1][0]
        self.assertEqual((args[args.index("--around")+1], args[-1]), ("7", "codex:s-1"))
        with self.assertRaisesRegex(search.SearchError, "nie ma takiej rozmowy"):
            search.show(self.c, "brak")
        with self.assertRaisesRegex(search.SearchError, "podaj miejsce"):
            search.show(self.c, "--server=http://x")

    # the command

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.search(types.SimpleNamespace(c=self.c), cli.parser().parse_args(["search", *argv]))
        return code, out.getvalue(), err.getvalue()

    def test_off_by_default_and_the_message_says_how_to_switch_on(self):
        code, _, err = self.run_cli("limit")
        self.assertEqual(code, 2)
        self.assertIn("hubi search --on", err)
        self.assertFalse(self.c.cache_base.exists())

    def test_command_and_off(self):
        self.on([match("limit", "2026-12-26T22:12:00Z")])
        code, out, _ = self.run_cli("limit", "Codexa")
        self.assertEqual(code, 0)
        self.assertIn("s1:5", out)
        self.assertEqual(self.calls()[-1][0][-1], "limit Codexa")
        self.assertEqual(self.run_cli()[0], 2)
        self.assertEqual(self.run_cli("--off", "limit")[0], 2)
        self.assertTrue(search.enabled(self.c))
        self.assertEqual(self.run_cli("--off")[0], 0)
        self.assertFalse(search.folder(self.c).exists())
        self.assertEqual(self.run_cli("--off")[0], 0)


if __name__ == "__main__":
    unittest.main()
