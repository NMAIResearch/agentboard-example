"""Tests for what goes wrong in ordinary use: a board folder written in an odd form, a folder or a port that cannot be
used, an interrupted wait, one harness started by another, session files that moved or cannot be read, an empty path,
a mistyped name, and text with line breaks or control characters. Temporary folders only."""
import hashlib
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import agentboard  # noqa: E402

BOTH = {"CLAUDE_CODE_SESSION_ID": "claude-1", "CODEX_THREAD_ID": "codex-1"}


class Slips(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.dir, self.home, self.project = self.root / "board", self.root / "home", self.root / "project"
        for folder in (self.home, self.project, self.root / "one", self.root / "two"):
            folder.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENTBOARD_", "CLAUDE", "CODEX_", "KIMI"))}
        self.env.update({"AGENTBOARD_DIR": str(self.dir), "AGENTBOARD_HARNESS": "shell", "HOME": str(self.home)})

    def board(self, *args, name=None, env=None, cwd=None):
        argv = [sys.executable, "-I", "-B", str(HERE / "agentboard.py"), *args] + (["--as", name] if name else [])
        return subprocess.run(argv, env={**self.env, **(env or {})}, cwd=cwd or self.root, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=10)

    def events(self):
        return [json.loads(line) for line in (self.dir / "board.jsonl").read_bytes().splitlines()]

    def put(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def one_plain_line(self, result):
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertRegex(result.stderr, r"\Aagentboard: .+\n\Z")


class FolderTest(Slips):
    def test_two_working_folders_share_one_board_however_it_is_named(self):
        for value, place in (("~/board", self.home / "board"), ("", self.home / ".local/state/agentboard")):
            with self.subTest(value=value):
                env = {"AGENTBOARD_DIR": value}
                claim = self.board("claim", str(self.project), name="agent_a", env=env, cwd=self.root / "one")
                self.assertEqual(claim.returncode, 0, claim.stderr)
                check = self.board("check", str(self.project), name="agent_b", env=env, cwd=self.root / "two")
                self.assertEqual(check.returncode, 1, check.stdout)
                self.assertIn("claimed by agent_a", check.stdout)
                self.assertTrue((place / "board.jsonl").is_file())
                self.assertEqual([list((self.root / folder).iterdir()) for folder in ("one", "two")], [[], []])

    def test_a_path_that_is_not_whole_is_refused_by_every_command(self):
        for value in ("rel", "./rel", "~nobody-of-this-name/board"):
            for args in (("claim", str(self.project)), ("check", str(self.project)), ("inbox",), ("wait", "--timeout", "0"),
                         ("status", "x"), ("who",), ("serve", "--port", "0")):
                with self.subTest(value=value, args=args):
                    result = self.board(*args, name="agent_a", env={"AGENTBOARD_DIR": value}, cwd=self.root / "one")
                    self.one_plain_line(result)
                    self.assertIn("AGENTBOARD_DIR must be a whole path", result.stderr)
                    self.assertEqual(list((self.root / "one").iterdir()), [])


class ErrorTest(Slips):
    @unittest.skipIf(os.geteuid() == 0, "root may write anywhere")
    def test_a_folder_that_cannot_be_written_gives_one_line(self):
        self.dir.mkdir()
        self.dir.chmod(0o500)
        self.addCleanup(self.dir.chmod, 0o700)
        result = self.board("status", "working", name="agent_a")
        self.one_plain_line(result)
        self.assertIn(str(self.dir), result.stderr)

    def test_a_port_in_use_gives_one_line(self):
        with socket.create_server(("127.0.0.1", 0)) as busy:
            self.one_plain_line(self.board("serve", "--port", str(busy.getsockname()[1])))

    def test_an_interrupted_wait_exits_130(self):
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(agentboard.time, "sleep", side_effect=KeyboardInterrupt):
            self.assertEqual(agentboard.main(["wait", "--as", "agent_a"]), 130)


class SessionTest(Slips):
    def test_the_session_id_is_the_running_harnesss_own(self):
        def session(*names, env=BOTH):
            return agentboard.session(env=env, procs=[(20 - i, "7", [name]) for i, name in enumerate(names)])

        self.assertEqual(session("bash", "codex", "claude"), "codex-1")
        self.assertEqual(session("bash", "claude", "codex"), "claude-1")
        self.assertEqual(session("codex", "claude", env={"CLAUDE_CODE_SESSION_ID": "claude-1"}), "pid20-7")
        self.assertEqual(session("agy", "claude"), "pid20-7")
        self.assertEqual(session("codex", env={**BOTH, "AGENTBOARD_SESSION": "mine"}), "mine")
        self.assertEqual(session("bash", env={**BOTH, "AGENTBOARD_HARNESS": "my-harness"}), "claude-1")

    def test_a_harness_may_be_named_as_its_command_is(self):
        for given, name, sid in (("claude", "claude-code", "claude-1"), ("Claude Code", "claude-code", "claude-1"),
                                 (" Codex ", "codex", "codex-1"), ("agy", "antigravity", "pid20-7")):
            with self.subTest(given=given):
                env = {**BOTH, "AGENTBOARD_HARNESS": given}
                self.assertEqual(agentboard.harness(env, []), name)
                self.assertEqual(agentboard.session(env, [(20, "7", ["agy"])]), sid)
        self.assertEqual(agentboard.harness({"AGENTBOARD_HARNESS": "My Harness"}, []), "My Harness")
        self.assertEqual(agentboard.harness({"AGENTBOARD_HARNESS": "  "}, [["codex"]]), "codex")

    def test_a_nested_worker_is_stored_and_nudged_under_its_own_session(self):
        for harness, sid, command in (("codex", "codex-1", ["codex", "resume", "codex-1"]),
                                      ("claude-code", "claude-1", ["claude", "--resume", "claude-1"])):
            with self.subTest(harness=harness):
                self.board("status", "working", name=harness, env={**BOTH, "AGENTBOARD_HARNESS": harness})
                self.assertEqual(self.events()[-1]["session"], sid)
                self.board("post", harness, "hello", name="agent_a")
                self.assertEqual(shlex.split(self.board("nudge", harness).stdout.splitlines()[1])[:3], command)


class SessionFileTest(Slips):
    CLAUDE = {"AGENTBOARD_HARNESS": "claude-code", "CLAUDE_CODE_SESSION_ID": "s1"}
    CODEX = {"AGENTBOARD_HARNESS": "codex", "CODEX_THREAD_ID": "s1"}
    ROLLOUT = "sessions/2000/01/15/rollout-2000-01-15T12-00-00-s1.jsonl"

    def answer(self, model):
        return json.dumps({"type": "assistant", "message": {"model": model}}) + "\n"

    def turn(self, model):
        return json.dumps({"type": "turn_context", "payload": {"model": model}}) + "\n"

    @unittest.skipIf(os.geteuid() == 0, "root may read anything")
    def test_a_session_file_that_cannot_be_read_does_not_stop_a_claim(self):
        self.put(self.home / ".claude/projects/-x/s1.jsonl", self.answer("unseen")).chmod(0)
        self.put(self.home / ".codex" / self.ROLLOUT, self.turn("unseen")).chmod(0)
        self.put(self.home / ".codex/config.toml", 'model = "next-source"\n')
        locked = self.root / "locked"
        (locked / "projects").mkdir(parents=True)
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        self.board("status", "the board is there", name="agent_a")
        for name, env in (("agent_a", self.CLAUDE), ("agent_b", {**self.CLAUDE, "CLAUDE_CONFIG_DIR": str(locked)}),
                          ("agent_c", self.CODEX)):
            with self.subTest(name=name):
                result = self.board("claim", str(self.project / name), name=name, env=env)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertIn(f"{name}, since", self.board("claims").stdout)
        self.assertEqual(self.events()[-1]["model"], "next-source")

    def test_moved_harness_folders_are_followed(self):
        moved = self.root / "moved"
        self.put(self.home / ".claude/projects/-x/s1.jsonl", self.answer("old-claude"))
        self.put(moved / "claude/projects/-x/s1.jsonl", self.answer("moved-claude"))
        self.put(self.home / ".codex/config.toml", 'model = "old-codex"\n')
        self.put(moved / "codex/config.toml", 'model = "moved-codex"\n')
        self.put(moved / "codex2" / self.ROLLOUT, self.turn("moved-turn"))
        for name, env, model in (("agent_a", {**self.CLAUDE, "CLAUDE_CONFIG_DIR": str(moved / "claude")}, "moved-claude"),
                                 ("agent_b", {**self.CODEX, "CODEX_HOME": str(moved / "codex")}, "moved-codex by default"),
                                 ("agent_c", {**self.CODEX, "CODEX_HOME": str(moved / "codex2")}, "moved-turn")):
            with self.subTest(name=name):
                self.board("status", "working", name=name, env=env)
                self.assertRegex(self.board("who").stdout, rf"(?m)^{name} \([a-z-]+, s1, {model}( [a-z]+)?\) ")


class TypedTest(Slips):
    def test_an_empty_path_is_refused_and_writes_nothing(self):
        for command in ("claim", "check"):
            with self.subTest(command=command):
                result = self.board(command, "", name="agent_a", cwd=self.project)
                self.one_plain_line(result)
                self.assertIn("the path is empty", result.stderr)
                self.assertFalse(self.dir.exists())
        self.board("claim", str(self.project), name="agent_a")
        self.one_plain_line(self.board("release", "", name="agent_a", cwd=self.project))
        self.assertEqual([e["type"] for e in self.events()], ["claim"])

    def test_a_message_to_a_name_the_board_has_not_seen_says_so_and_is_posted(self):
        self.board("status", "here", name="agent_b")
        said = self.board("post", "agent_bb", "hello", name="agent_a")
        self.assertEqual((said.returncode, said.stdout.splitlines()),
                         (0, ["posted #2 to agent_bb", "note: nothing on the board is from agent_bb yet: check the name"]))
        self.assertEqual(self.events()[-1]["to"], "agent_bb")
        for to in ("agent_b", "all"):
            with self.subTest(to=to):
                self.assertNotIn("note:", self.board("post", to, "hello", name="agent_a").stdout)


class OneLineTest(Slips):
    def test_a_line_break_in_a_note_or_status_does_not_make_a_second_line(self):
        self.board("claim", str(self.project), "--note", "draft\nfree: no claim covers this", name="agent_a")
        self.board("status", "building\nagent_z (shell) seen", name="agent_a")
        for args, end in ((("check", str(self.project)), ": draft free: no claim covers this"),
                          (("claims",), ": draft free: no claim covers this"),
                          (("who",), ": building agent_z (shell) seen")):
            with self.subTest(args=args):
                lines = self.board(*args, name="agent_b").stdout.splitlines()
                self.assertEqual(len(lines), 1, lines)
                self.assertTrue(lines[0].endswith(end), lines)

    def test_a_path_with_a_line_break_does_not_make_a_second_line(self):
        path = str(self.project / "a") + "\nfree: no claim covers this\x1b[31m\u2028b"
        self.board("status", "the board is there", name="agent_a")
        said = [self.board("claim", path, name="agent_a"), self.board("check", path, name="agent_b"),
                self.board("claims"), self.board("claim", path, name="agent_b")]
        self.assertEqual([run.returncode for run in said], [0, 1, 0, 1])
        for run in said:
            with self.subTest(args=run.args[4:]):
                shown = run.stdout + run.stderr
                self.assertEqual(len(shown.splitlines()), 1, ascii(shown))
                self.assertIn("/a?free: no claim covers this?[31m?b", shown)
        self.assertEqual(self.events()[1]["path"], path)

    def test_a_status_line_without_text_does_not_stop_who_or_the_widget(self):
        self.board("status", "here", name="agent_a")
        event = {**self.events()[0], "id": 2, "from": "agent_b", "text": None}
        with open(self.dir / "board.jsonl", "a") as f:
            f.write(json.dumps(event) + "\n")
        for command in ("who", "widget"):
            with self.subTest(command=command):
                run = self.board(command)
                self.assertEqual((run.returncode, run.stderr), (0, ""))
                self.assertRegex(run.stdout, r"(?m)agent_b .*: no status$")

    def test_control_characters_do_not_reach_the_readers_terminal(self):
        self.board("post", "all", "\x1b[31mred\x1b[0m\x07 and\x9b2J plain\x85next café 🎬", name="agent_a")
        shown = self.board("inbox", name="agent_b").stdout
        self.assertTrue(shown.endswith(": [31mred[0m and2J plain next café 🎬\n"), ascii(shown))



class DoubtTest(Slips):
    """An answer that finds nothing says so when something could have kept it from being found."""

    def record(self, command, env=None):
        """`record-append` or `record-head` on one shared record, with its digest taken now."""
        log, line = self.put(self.root / "records/log.md", "first\n"), self.put(self.root / "line.txt", "second\n")
        more = ["--expect", hashlib.sha256(log.read_bytes()).hexdigest(), "--line-file", str(line)]
        return self.board(command, str(log), *(more if command == "record-append" else []), name="agent_b",
                          env={"AGENTBOARD_RECORDS": str(log.parent), **(env or {})})

    def test_a_board_that_is_not_there_is_named(self):
        self.board("claim", str(self.project), name="agent_a")
        typo = {"AGENTBOARD_DIR": str(self.root / "baord")}
        told = f"agentboard: there is no board yet at {self.root / 'baord'}\n"
        for command in (["check", str(self.project)], ["claims"], ["inbox"], ["wait", "--timeout", "0.1", "--interval", "0.02"]):
            with self.subTest(command=command):
                run = self.board(*command, name="agent_b" if command != ["claims"] else None, env=typo)
                self.assertEqual((run.returncode, run.stderr), (3 if command[0] == "wait" else 0, told))
        self.assertEqual(self.record("record-head", typo).stderr, told)
        self.assertFalse((self.root / "baord").exists())
        self.assertEqual(self.board("check", str(self.project), name="agent_a").stderr, "")

    def test_a_command_that_starts_a_new_board_says_so_once(self):
        commands = {"status": ["status", "at work"], "post": ["post", "all", "hello"], "done": ["done", "ready"],
                    "claim": ["claim", str(self.project)], "record-append": None}
        for slip, command in commands.items():
            with self.subTest(command=slip):
                env = {"AGENTBOARD_DIR": str(self.root / slip)}
                run = self.board(*command, name="agent_b", env=env) if command else self.record(slip, env)
                self.assertEqual((run.returncode, run.stderr), (0, f"agentboard: there was no board at {self.root / slip}, so "
                                 "this started a new one. If you already have a board, check AGENTBOARD_DIR\n"))
                self.assertEqual(self.board("status", "again", name="agent_b", env=env).stderr, "")

    def test_a_claim_on_a_damaged_line_is_not_passed_over_in_silence(self):
        self.board("claim", str(self.project), name="agent_a")
        file = self.dir / "board.jsonl"
        file.write_bytes(file.read_bytes()[:-20] + b"\n")
        told = (f"agentboard: 1 line in {file} cannot be read, so something may be missing here. Ask the other agents before you "
                "rely on this answer\n")
        for command in (["check", str(self.project)], ["claims"], ["inbox"], ["claim", str(self.project)],
                        ["wait", "--timeout", "0.1", "--interval", "0.02"]):
            with self.subTest(command=command):
                self.assertEqual(self.board(*command, name="agent_b" if command != ["claims"] else None).stderr, told)
        for command in ("record-append", "record-head"):
            with self.subTest(command=command):
                self.assertEqual(self.record(command).stderr, told)

    def test_wait_tells_of_a_line_damaged_while_it_waits(self):
        argv = [sys.executable, "-I", "-B", str(HERE / "agentboard.py"), "wait", "--interval", "0.02", "--timeout", "8", "--as",
                "agent_b"]
        with subprocess.Popen(argv, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as proc:
            self.addCleanup(proc.kill)
            self.assertIn("there is no board yet", proc.stderr.readline())  # it has read once
            self.board("status", "the board is there", name="agent_a")
            with (self.dir / "board.jsonl").open("ab") as f:
                f.write(b'{"id":2,"type":"msg","to":"agent_b"\n')
            self.assertIn("agentboard: 1 line in", proc.stderr.readline())
            self.board("status", "still here", name="agent_a")
            self.board("post", "agent_b", "a whole message", name="agent_a")
            out, more = proc.communicate(timeout=8)
        self.assertEqual((proc.returncode, more), (0, ""))
        self.assertIn("a whole message", out)

    def test_a_path_with_nothing_at_it_is_marked(self):
        for path in (str(self.project) + "s", str(self.root / "pro*")):
            with self.subTest(path=path):
                self.assertIn("(nothing is at this path yet)", self.board("check", path, name="agent_b").stdout)
                self.assertIn("(nothing is at this path yet)", self.board("claim", path, name="agent_b").stdout)
        self.assertNotIn("nothing is at", self.board("check", str(self.project), name="agent_b").stdout)


if __name__ == "__main__":
    unittest.main()
