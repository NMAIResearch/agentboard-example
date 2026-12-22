"""Shared records, stale claims and message kinds. Synthetic boards and records in temporary folders only."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

COPY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(COPY))
import agentboard


CLI = COPY / "agentboard.py"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def run_node(node, script):
    env = {k: v for k, v in os.environ.items() if k != "NODE_OPTIONS"}
    return subprocess.run([node, "-"], input=script, env=env, capture_output=True, encoding="utf-8", timeout=10, check=False)


class Fixture(unittest.TestCase):
    def setUp(self):
        lifetime = tempfile.TemporaryDirectory(prefix="board-records-test-")
        self.addCleanup(lifetime.cleanup)
        self.place = Path(lifetime.name).resolve()
        self.records = self.place / "shared records"
        self.board = self.records / "state" / "board"
        self.board.mkdir(parents=True)
        self.ledger = self.board / "board.jsonl"
        self.target = self.records / "shared.md"
        self.before = "Invented café\n".encode()
        self.target.write_bytes(self.before)
        self.source = self.place / "input.txt"
        self.line = "Invented update Δ\n".encode()
        self.source.write_bytes(self.line)
        self.at = datetime.now(timezone.utc)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTBOARD_")}
        self.env.update({"AGENTBOARD_DIR": str(self.board), "AGENTBOARD_RECORDS": str(self.records), "AGENTBOARD_HARNESS": "shell",
                         "AGENTBOARD_SESSION": "records-fixture", "AGENTBOARD_MODEL": "invented"})

    def args(self, *words, name="editor"):
        return [*map(str, words), "--as", name]

    def call(self, *words, name="editor", script=CLI):
        return subprocess.run([sys.executable, "-IB", str(script), *self.args(*words, name=name)], env=self.env,
                              capture_output=True, text=True, timeout=15, check=False)

    def events(self):
        return [json.loads(line) for line in self.ledger.read_text().splitlines()] if self.ledger.exists() else []

    def add(self, event_type, who, *, age=0, **fields):
        event = {"id": len(self.events()) + 1, "type": event_type, "from": who, **fields,
                 "ts": (self.at - timedelta(days=age)).isoformat()}
        with self.ledger.open("a") as output:
            output.write(json.dumps(event) + "\n")
        return event

    def append_words(self, *, path=None, data=None, line=None):
        return ("record-append", self.target if path is None else path,
                "--expect", sha(self.before if data is None else data),
                "--line-file", self.source if line is None else line)


class Records(Fixture):
    def test_compare_mismatch_has_its_own_exit_and_creates_no_files(self):
        seen = sorted(self.records.rglob("*"))
        outcome = self.call(*self.append_words(data=b"stale input"))
        self.assertEqual(outcome.returncode, 4, outcome.stderr)
        self.assertIn("digest differs", outcome.stderr)
        self.assertEqual(self.target.read_bytes(), self.before)
        self.assertEqual(sorted(self.records.rglob("*")), seen)

    def test_append_round_trip_preserves_every_old_byte_mode_and_audit(self):
        old = b"Before\r\n" + self.before
        self.target.write_bytes(old)
        self.target.chmod(0o640)
        got = self.call(*self.append_words(data=old))
        self.assertEqual(got.returncode, 0, got.stderr)
        appended = old + self.line
        self.assertEqual(self.target.read_bytes(), appended)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o640)
        self.assertEqual([e["type"] for e in self.events()], ["record_prepare", "record_append"])
        first, last = self.events()
        self.assertEqual((last["writer"], last["from"], last["path"], last["intent"]),
                         ("editor", "editor", str(self.target), first["id"]))
        self.assertEqual(last["before"], {"sha256": sha(old), "lines": 2})
        self.assertEqual(last["after"], {"sha256": sha(appended), "lines": 3})
        # The line itself is never logged, neither as written nor with its last letter escaped.
        self.assertNotIn("Invented update", self.ledger.read_text())
        head = self.call("record-head", self.target)
        self.assertEqual(head.returncode, 0, head.stderr)
        self.assertIn(sha(appended), head.stdout)
        self.assertIn("3 lines", head.stdout)
        self.assertIn("matches the last recorded", head.stdout)
        self.target.write_text("Invented edit by another writer\n")
        saved = self.ledger.read_bytes()
        head = self.call("record-head", self.target)
        self.assertEqual(head.returncode, 1)
        self.assertIn(sha(appended), head.stdout)
        self.assertIn("differs from the last recorded head", head.stdout)
        self.assertEqual(self.ledger.read_bytes(), saved)

    def test_head_reports_missing_file_and_no_record_with_read_only_ledgers(self):
        before = self.call("record-head", self.target)
        self.assertEqual(before.returncode, 1)
        self.assertIn("no completed append recorded", before.stdout)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.call(*self.append_words()).returncode, 0)
        self.target.unlink()
        saved = self.ledger.read_bytes()
        historic = self.call("record-head", self.target)
        self.assertEqual(historic.returncode, 1)
        self.assertEqual(self.ledger.read_bytes(), saved)
        self.assertIn(sha(self.before + self.line), historic.stdout)
        self.assertIn("cannot verify", historic.stdout)

    def test_append_handles_empty_targets_one_final_newline_and_crlf(self):
        cases = (("empty", b"", b"new", b"new\n"),
                 ("crlf", b"old\r\n", b"new\r\n", b"old\r\nnew\r\n"),
                 ("blank", b"old\n", b"\n", b"old\n\n"))
        for filename, original, item, expected in cases:
            with self.subTest(filename=filename):
                target = self.records / (filename + ".md")
                target.write_bytes(original)
                self.source.write_bytes(item)
                result = self.call(*self.append_words(path=target, data=original))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(target.read_bytes(), expected)

    def test_refuses_multiline_invalid_utf8_and_non_boundary_targets(self):
        for payload in (b"two\nlines\n", b"double\n\n", b"bare\r", b"\xff", b"", "one\u2028two".encode()):
            with self.subTest(payload=payload):
                self.source.write_bytes(payload)
                refusal = self.call(*self.append_words())
                self.assertEqual(refusal.returncode, 1, refusal.stderr)
        self.source.write_bytes(self.line)
        missing = self.call(*self.append_words(line=self.place / "absent"))
        self.assertEqual(missing.returncode, 1)
        self.assertNotIn("Traceback", missing.stderr)
        never = self.records / "never-made.md"
        for data in (b"", self.before):
            missing = self.call(*self.append_words(path=never, data=data))
            self.assertEqual(missing.returncode, 1)
            self.assertIn("No such file", missing.stderr)
            self.assertNotIn("Traceback", missing.stderr)
            self.assertFalse(never.exists())
        for body in (b"no final newline", b"binary\x00\n", b"invalid\xff\n"):
            with self.subTest(body=body):
                self.target.write_bytes(body)
                failure = self.call(*self.append_words(data=body))
                self.assertEqual(failure.returncode, 1, failure.stderr)
                self.assertEqual(self.target.read_bytes(), body)
        self.assertFalse(self.ledger.exists())

    def test_only_files_inside_the_named_folder_and_not_the_boards_own_are_records(self):
        outside = self.place / "other.md"
        cases = ((outside, "outside the folder AGENTBOARD_RECORDS names"), (self.records, "outside the folder AGENTBOARD_RECORDS names"),
                 (self.board / "leads.txt", "are not records"), (self.records / "shared.md.lock", "are not records"),
                 (self.records / "sub" / ".." / "shared.md", "without parent steps"))
        for location, words in cases:
            with self.subTest(location=location.name):
                if location != self.records and ".." not in location.parts:
                    location.write_bytes(self.before)
                for command in (self.append_words(path=location), ("record-head", location)):
                    denied = self.call(*command)
                    self.assertEqual(denied.returncode, 1, denied.stderr)
                    self.assertIn(words, denied.stderr)
                    self.assertNotIn("Traceback", denied.stderr)
        self.assertEqual(outside.read_bytes(), self.before)
        self.assertFalse(self.ledger.exists())

    def test_without_the_setting_or_with_a_bad_one_nothing_is_a_record(self):
        for setting, words in ((None, "set AGENTBOARD_RECORDS"), ("", "set AGENTBOARD_RECORDS"), ("relative/folder", "absolute path"),
                               (str(self.place / "absent"), "folder that exists"), (str(self.target), "folder that exists")):
            with self.subTest(setting=setting):
                self.env.pop("AGENTBOARD_RECORDS", None)
                if setting is not None:
                    self.env["AGENTBOARD_RECORDS"] = setting
                for command in (self.append_words(), ("record-head", self.target)):
                    refused = self.call(*command)
                    self.assertEqual(refused.returncode, 1, refused.stderr)
                    self.assertIn(words, refused.stderr)
                    self.assertEqual(refused.stdout, "")
        self.assertEqual(self.target.read_bytes(), self.before)
        self.assertFalse(self.ledger.exists())

    def test_the_folder_may_be_named_through_a_link_but_a_link_inside_it_is_refused(self):
        named = self.place / "by another name"
        named.symlink_to(self.records, target_is_directory=True)
        self.env["AGENTBOARD_RECORDS"] = str(named)
        body = self.before
        for path in (named / "shared.md", self.target):
            with self.subTest(path=path.parent.name):
                self.assertEqual(self.call(*self.append_words(path=path, data=body)).returncode, 0)
                body += self.line
                self.assertEqual(self.target.read_bytes(), body)
        self.assertEqual({e["path"] for e in self.events()}, {str(self.target)})
        elsewhere = self.place / "outside.md"
        elsewhere.write_bytes(self.before)
        (self.records / "inner.md").symlink_to(elsewhere)
        (self.records / "twin.md").symlink_to(self.target)
        for link, digest_of in (("inner.md", self.before), ("twin.md", body)):
            with self.subTest(link=link):
                refused = self.call(*self.append_words(path=named / link, data=digest_of))
                self.assertEqual(refused.returncode, 1)
                self.assertIn("symbolic link", refused.stderr)
        self.assertEqual(elsewhere.read_bytes(), self.before)
        self.assertEqual(self.target.read_bytes(), body)

    def test_the_first_append_makes_a_board_that_is_not_there_yet(self):
        self.env["AGENTBOARD_DIR"] = str(self.place / "new" / "board")
        self.assertEqual(self.call(*self.append_words(data=b"stale input")).returncode, 4)
        self.assertFalse((self.place / "new").exists())
        done = self.call(*self.append_words())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.target.read_bytes(), self.before + self.line)
        made = self.place / "new" / "board" / "board.jsonl"
        self.assertTrue(made.is_file())
        self.assertEqual([json.loads(row)["type"] for row in made.read_text().splitlines()], ["record_prepare", "record_append"])
        self.assertFalse(self.ledger.exists())

    def test_linked_targets_cannot_redirect_an_append(self):
        outside = self.place / "other"
        outside.mkdir()
        outside_target = outside / self.target.name
        outside_target.write_bytes(self.before)
        link = self.records / "linked-dir"
        link.symlink_to(outside, target_is_directory=True)
        leaf = self.records / "linked.md"
        leaf.symlink_to(outside_target)
        hard = self.records / "other-name.md"
        os.link(outside_target, hard)
        for alias in (link / self.target.name, leaf, hard):
            with self.subTest(alias=alias.name):
                self.assertEqual(self.call(*self.append_words(path=alias)).returncode, 1)
                self.assertEqual(outside_target.read_bytes(), self.before)
        self.assertFalse(self.ledger.exists())

    def test_board_audit_file_cannot_be_redirected_by_a_link(self):
        elsewhere = self.place / "outside-ledger.jsonl"
        elsewhere.write_bytes(b"")
        self.ledger.symlink_to(elsewhere)
        result = self.call(*self.append_words())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(elsewhere.read_bytes(), b"")
        self.assertEqual(self.target.read_bytes(), self.before)

    def test_conflicting_current_claim_refuses_but_stale_claim_does_not(self):
        old = self.add("claim", "other", path=str(self.target.parent))
        refused = self.call(*self.append_words())
        self.assertEqual(refused.returncode, 1)
        self.assertIn("active claim from other", refused.stderr)
        old["ts"] = (self.at - timedelta(days=16)).isoformat()
        self.ledger.write_text(json.dumps(old) + "\n")
        allowed = self.call(*self.append_words())
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(len(self.events()), 3)

    def test_two_writers_at_same_digest_have_one_committed_append(self):
        # The first writer stops after its digest check, under the lock, until the second has had a second to get past it.
        wrapper = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import agentboard
inside, go = Path(sys.argv[2]), Path(sys.argv[3])
write = agentboard.write_events
def held(*args, **kwargs):
    inside.touch()
    end = time.monotonic() + 20
    while not go.exists() and time.monotonic() < end:
        time.sleep(0.01)
    return write(*args, **kwargs)
agentboard.write_events = held
sys.exit(agentboard.main(sys.argv[4:]))
"""
        inside, go = self.place / "inside", self.place / "go"
        pipes = {"env": self.env, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
        with subprocess.Popen([sys.executable, "-IB", "-c", wrapper, str(COPY), str(inside), str(go),
                               *self.args(*self.append_words(), name="first")], **pipes) as first:
            try:
                end = time.monotonic() + 15
                while not inside.exists() and first.poll() is None and time.monotonic() < end:
                    time.sleep(0.01)
                self.assertTrue(inside.exists(), "the first writer never reached its write")
                with subprocess.Popen([sys.executable, "-IB", str(CLI), *self.args(*self.append_words(), name="second")],
                                      **pipes) as second:
                    try:
                        with self.assertRaises(subprocess.TimeoutExpired, msg="the second writer did not wait"):
                            second.wait(timeout=1)
                    finally:
                        go.touch()
                    second.communicate(timeout=15)
            finally:
                go.touch()
            first.communicate(timeout=15)
        self.assertEqual((first.returncode, second.returncode), (0, 4))
        self.assertEqual(self.target.read_bytes(), self.before + self.line)
        self.assertEqual([(r["type"], r["from"]) for r in self.events()], [("record_prepare", "first"), ("record_append", "first")])

    def test_kill_before_and_after_swap_leaves_whole_record_and_recovers_intent(self):
        wrapper = """
import sys, os, signal
sys.path.insert(0, sys.argv[1])
import agentboard
phase = sys.argv[2]
original = os.replace
def stop(*args, **kwargs):
    if phase == 'after':
        original(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)
agentboard.os.replace = stop
sys.exit(agentboard.main(sys.argv[3:]))
"""
        for phase, on_disk in (("before", self.before), ("after", self.before + self.line)):
            with self.subTest(phase=phase):
                target = self.records / f"killed-{phase}.md"
                target.write_bytes(self.before)
                argv = self.args(*self.append_words(path=target), name="interrupted-editor")
                killed = subprocess.run([sys.executable, "-IB", "-c", wrapper, str(COPY), phase, *argv],
                                        capture_output=True, env=self.env, timeout=15, check=False)
                self.assertEqual(killed.returncode, -signal.SIGKILL)
                self.assertEqual(target.read_bytes(), on_disk)
                before = self.events()[-1]
                self.assertEqual(before["type"], "record_prepare")
                head = self.call("record-head", target)
                self.assertEqual(head.returncode, 1)
                self.assertIn("unresolved append", head.stdout)
                which = "original" if phase == "before" else "proposed result"
                self.assertIn(f"matches the {which}", head.stdout)
                replay = self.call(*self.append_words(path=target, data=on_disk), name="next-editor")
                self.assertEqual(replay.returncode, 0, replay.stderr)
                recovery = next(e for e in self.events() if e.get("intent") == before["id"])
                self.assertEqual(recovery["type"], "record_resolution" if phase == "before" else "record_append")
                self.assertEqual((recovery["from"], recovery["writer"]), ("next-editor", "interrupted-editor"))
                self.assertEqual(target.read_bytes(), on_disk + self.line)
                self.assertEqual(self.call("record-head", target).returncode, 0)

    def test_recovery_distinguishes_outside_edit_from_completed_intent(self):
        original = {"sha256": sha(self.before), "lines": 1}
        planned = {"sha256": sha(self.before + self.line), "lines": 2}
        interrupted = self.add("record_prepare", "interrupted-editor", path=str(self.target),
                               before=original, after=planned)
        changed = b"Independent fixture edit\n"
        self.target.write_bytes(changed)
        head = self.call("record-head", self.target)
        self.assertIn("could not confirm either digest", head.stdout)
        result = self.call(*self.append_words(data=changed), name="next-editor")
        self.assertEqual(result.returncode, 0, result.stderr)
        event = next(e for e in self.events() if e.get("intent") == interrupted["id"])
        self.assertEqual((event["type"], event["outcome"]), ("record_resolution", "unverified"))
        self.assertEqual(self.target.read_bytes(), changed + self.line)

    def test_change_between_audit_intent_and_swap_is_preserved(self):
        write = agentboard.write_events
        other = b"Another fixture writer ignored the lock\n"

        def changed(directory, events, new, **kwargs):
            rows = write(directory, events, new, **kwargs)
            if rows and rows[-1]["type"] == "record_prepare":
                self.target.write_bytes(other)
            return rows

        with patch.dict(os.environ, self.env), patch.object(agentboard, "write_events", side_effect=changed):
            result = agentboard.main(self.args(*self.append_words()))
        self.assertEqual(result, 1)
        self.assertEqual(self.target.read_bytes(), other)
        self.assertEqual([r["type"] for r in self.events()], ["record_prepare"])

class Claims(Fixture):
    def make_claim(self, name="absent-seat", days=16, path=None):
        return self.add("claim", name, age=days, path=str(path or self.target))

    def test_staleness_is_a_single_elapsed_day_setting_and_bad_time_stays_active(self):
        claim = self.make_claim(days=14)
        at_limit = self.at
        self.assertTrue(agentboard.claim_statuses([claim], at_limit)[0]["stale"])
        shortly_before = at_limit - timedelta(microseconds=1)
        self.assertFalse(agentboard.claim_statuses([claim], shortly_before)[0]["stale"])
        with patch.object(agentboard, "CLAIM_STALE_DAYS", 15):
            self.assertFalse(agentboard.claim_statuses([claim], at_limit)[0]["stale"])
        damaged = {**claim, "ts": "unreadable"}
        self.assertIsNone(agentboard.claim_statuses([damaged], at_limit)[0]["holder_days"])
        self.assertFalse(agentboard.claim_statuses([damaged], at_limit)[0]["stale"])

    def test_stale_appears_in_claims_who_check_and_state_without_release(self):
        old = self.make_claim()
        before = self.ledger.read_bytes()
        for command in (("claims",), ("who",), ("check", self.target)):
            with self.subTest(command=command[0]):
                result = self.call(*command)
                self.assertEqual(result.returncode, 0)
                self.assertIn("stale claim #1 by absent-seat (16 days since last seen)", result.stdout)
        self.assertIn("free: no current claim", self.call("check", self.target).stdout)
        with patch.dict(os.environ, self.env), patch.object(agentboard, "now", return_value=self.at):
            claims = agentboard.state()["claims"]
        self.assertEqual([(row["id"], row["stale"], row["holder_days"]) for row in claims], [(old["id"], True, 16)])
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_stale_claim_does_not_block_reclaim_but_current_claim_does(self):
        self.make_claim()
        accepted = self.call("claim", self.target, name="new-seat")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn("stale claim #1 by absent-seat", accepted.stdout)
        held = self.call("claim", self.target, name="third-seat")
        self.assertEqual(held.returncode, 1)
        self.assertIn("claimed by new-seat", held.stderr)
        self.assertIn("stale claim #1 by absent-seat", held.stderr)
        self.assertEqual(len(self.events()), 2)

    def test_returning_holder_keeps_and_refreshes_same_claim(self):
        old = self.make_claim()
        live = self.call("status", "Returned to board", name=old["from"])
        self.assertEqual(live.returncode, 0)
        claims = self.call("claims")
        self.assertIn("#1", claims.stdout)
        self.assertNotIn("stale", claims.stdout)
        self.assertEqual(self.call("check", self.target).returncode, 1)
        refused = self.call("release-stale", "#1", "--reason", "Invented maintenance")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("not stale", refused.stderr)
        self.assertEqual(len(self.events()), 2)

    def test_release_stale_by_id_or_path_or_all_records_every_actor_and_reason(self):
        first = self.make_claim()
        paths = [self.records / s for s in ("path-a", "path-b", "path-c", "path-d")]
        for idx, path in enumerate(paths):
            self.make_claim(f"other-{idx}", days=16 if idx < 3 else 1, path=path)
        reason = "Scheduled maintenance"
        for choice in (("#1",), (paths[0],), ("--all",)):
            result = self.call("release-stale", *choice, "--reason", reason)
            self.assertEqual(result.returncode, 0, result.stderr)
        events = self.events()
        self.assertEqual([r["claim"] for r in events if r["type"] == "release"], [1, 2, 3, 4])
        self.assertEqual([(r["from"], r["holder"], r["path"], r["reason"]) for r in events if r["type"] == "release"],
                         [("editor", first["from"], str(self.target), reason)]
                         + [("editor", f"other-{idx}", str(paths[idx]), reason) for idx in range(3)])
        self.assertEqual(agentboard.active_claims(events)[0]["id"], 5)
        self.assertEqual(len(agentboard.active_claims(events)), 1)

    def test_a_target_of_only_a_hash_sign_or_an_odd_digit_is_refused_without_an_error(self):
        self.make_claim()
        self.make_claim("current", days=0, path=self.records / "other")
        before = self.ledger.read_bytes()
        for command, target in (("release-stale", "#"), ("release-stale", "##"), ("release-stale", "\u00b2"), ("release", "\u00b2")):
            with self.subTest(command=command, target=target):
                refused = self.call(command, target, "--reason", "Fixture")
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertNotIn("Traceback", refused.stderr)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_invalid_stale_release_neither_releases_nor_requires_force(self):
        live = self.make_claim(days=1)
        stale = self.make_claim("older-one")
        self.make_claim("older-two")
        before = self.ledger.read_bytes()
        for selection, words in ((("--all", stale["id"]), "one stale claim id or path, or use --all"), (("#404",), "no recorded claim matches"),
                                 ((f"#{live['id']}",), "is not stale"), ((self.target,), "several stale claims"),
                                 ((), "one stale claim id or path, or use --all")):
            with self.subTest(selection=selection):
                refused = self.call("release-stale", *selection, "--reason", "Fixture")
                self.assertEqual(refused.returncode, 1)
                self.assertIn(words, refused.stderr)
        self.assertEqual(self.call("release-stale", str(stale["id"])).returncode, 2)
        self.assertEqual(self.ledger.read_bytes(), before)
        freed = self.call("release-stale", str(stale["id"]), "--reason", "Fixture")
        self.assertEqual(freed.returncode, 0, freed.stderr)
        self.assertEqual([c["id"] for c in agentboard.active_claims(self.events())], [1, 3])


class Messages(Fixture):
    def test_kind_projection_in_read_wait_log_state_and_old_default(self):
        older = self.add("msg", "reviewer", to="editor", text="Earlier note")
        wrote = self.call("post", "editor", "Next question", "--kind", "question", "--re", older["id"], name="reviewer")
        self.assertEqual(wrote.returncode, 0, wrote.stderr)
        sent = self.call("post", "editor", "Default kind", name="reviewer")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        log = [json.loads(line) for line in self.call("log").stdout.splitlines()]
        self.assertEqual([e["kind"] for e in log], ["note", "question", "note"])
        self.assertNotIn("kind", self.events()[0])
        wait = self.call("wait", "--timeout", 0)
        self.assertIn("[question] reviewer: Next question", wait.stdout)
        self.assertIn("[note] reviewer: Earlier note", wait.stdout)
        self.assertEqual(len(self.events()), 3)
        read = self.call("read", older["id"])
        self.assertIn("[note] from reviewer", read.stdout)
        self.assertIn("#2 from reviewer [question]", read.stdout)
        with patch.dict(os.environ, self.env):
            current = agentboard.state()
        self.assertEqual([m["kind"] for m in current["messages"]], ["note", "question", "note"])
        thread = next(t for t in current["threads"] if t["root"] == older["id"])
        self.assertEqual([m["kind"] for m in thread["msgs"]], ["note", "question"])

    def test_inbox_kind_filter_marks_only_its_matches_and_filters_before_limit(self):
        early = self.add("msg", "reviewer", to="editor", kind="escalation", text="First escalation")
        for ordinal in range(agentboard.INBOX_MAX + 1):
            self.add("msg", "reviewer", to="editor", text=f"Note {ordinal}")
        delta = self.call("inbox", "--all", "--kind", "escalation")
        self.assertIn("[escalation]", delta.stdout)
        self.assertNotIn("Note 0", delta.stdout)
        self.assertEqual(len(self.events()), agentboard.INBOX_MAX + 2)
        unread = self.call("inbox", "--kind", "escalation")
        self.assertIn("First escalation", unread.stdout)
        self.assertEqual(self.events()[-1]["msgs"], [early["id"]])
        self.assertEqual(self.call("inbox", "--kind", "escalation").stdout.strip(), "no unread escalation messages")
        self.assertIn("Note 0", self.call("inbox", "--peek", "--kind", "note").stdout)

    def test_every_kind_can_be_sent_and_asked_for(self):
        kinds = ("note", "question", "task", "result", "escalation")
        for kind in kinds:
            self.assertEqual(self.call("post", "editor", f"Invented {kind}", "--kind", kind, name="reviewer").returncode, 0)
        self.assertEqual([e["kind"] for e in self.events()], list(kinds))
        for kind in kinds:
            with self.subTest(kind=kind):
                shown = self.call("inbox", "--kind", kind).stdout
                self.assertIn(f"Invented {kind}", shown)
                self.assertEqual(shown.count("Invented"), 1)

    def test_kind_choice_and_message_size_still_refuse_invalid_input(self):
        self.assertEqual(self.call("post", "all", "x", "--kind", "not-a-kind").returncode, 2)
        self.assertEqual(self.call("inbox", "--kind", "not-a-kind").returncode, 2)
        self.assertEqual(self.call("post", "all", "x" * 601, "--kind", "result").returncode, 1)
        self.assertEqual(self.call("post", "all", "x" * 600, "--kind", "result", "--check").returncode, 0)
        self.assertFalse(self.ledger.exists())
        good = self.call("post", "all", "x" * 600, "--kind", "result")
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual((self.events()[0]["kind"], len(self.events()[0]["text"])), ("result", 600))

    def test_page_renders_message_kind_and_holder_days_with_its_own_script(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is needed to run the page's script")
        functions = re.findall(r"^(?:function (?:el|messageBody|claims)\([^\n]+\{\n.*?^\})",
                               agentboard.SCRIPT, flags=re.M | re.S)
        self.assertEqual(len(functions), 3)
        harness = """
// Only what is put into the page counts: a text set on a node that is never appended is not in the answer.
const node = () => ({kids: [], own: '', style: {}, append(...more) { this.kids.push(...more); },
  set textContent(text) { this.own = text; }, set className(value) {}});
const texts = n => typeof n === 'string' ? [n] : [n.own, ...n.kids.flatMap(texts)];
const document = {createElement: node, createTextNode: s => s};
const places = {}, $ = key => places[key] || (places[key] = node());
const fmt = t => t, age = t => t, place = p => p,
      fill = (id, rows) => $(id).append(...rows), fold = fill;
"""
        work = harness + "\n".join(functions) + """
const body = messageBody({from:'o',to:'r',kind:'result',id:3,ts:'now',text:'fixture'});
claims({claims:[{id:4,from:'o',path:'fixture',ts:'then',age_seconds:16000,holder_days:16,stale:true,folded:true}]});
console.log(JSON.stringify([...texts(body), ...Object.values(places).flatMap(texts)]));
"""
        result = run_node(node, work)
        self.assertEqual(result.returncode, 0, result.stderr)
        values = json.loads(result.stdout)
        self.assertIn("result", values)
        self.assertIn("Stale · holder last seen 16 days ago", values)
        self.assertIn("1 open · 1 stale · the bar fills over a day", values)


class ReturningClaims(Fixture):
    def old_claim(self, path=None, name="returning-seat"):
        return self.add("claim", name, age=16, path=str(path or self.target))

    def test_exact_stale_self_reclaim_refreshes_original_id_once_and_restores_exclusion(self):
        old = self.old_claim()
        answer = self.call("claim", self.target, name=old["from"])
        self.assertEqual(answer.returncode, 0, answer.stderr)
        self.assertIn("refreshed #1", answer.stdout)
        self.assertNotIn("stale claim #1", answer.stdout)
        self.assertNotIn("exclusive cover", answer.stdout)
        events = self.events()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1]["type"], "status")
        self.assertEqual(events[-1]["from"], old["from"])
        active = agentboard.claim_statuses(events, agentboard.now())
        self.assertEqual([(c["id"], c["stale"]) for c in active], [(1, False)])
        self.assertEqual(self.call("check", self.target, name="other-seat").returncode, 1)
        self.assertEqual(self.call("release-stale", "#1", "--reason", "Invented cleanup").returncode, 1)
        repeated = self.call("claim", self.target, name=old["from"])
        self.assertEqual(repeated.returncode, 0)
        self.assertNotIn("exclusive cover", repeated.stdout)
        self.assertEqual(len(self.events()), 2)

    def test_child_self_reclaim_refreshes_parent_without_a_stale_self_warning(self):
        old = self.old_claim(path=self.records)
        answer = self.call("claim", self.target, name=old["from"])
        self.assertEqual(answer.returncode, 0, answer.stderr)
        self.assertNotIn("stale claim #1", answer.stdout)
        self.assertNotIn("exclusive cover", answer.stdout)
        self.assertEqual([(c["id"], c["stale"]) for c in agentboard.claim_statuses(self.events(), agentboard.now())],
                         [(1, False), (2, False)])

    def test_parent_self_reclaim_refreshes_child_without_a_stale_self_warning(self):
        old = self.old_claim()
        answer = self.call("claim", self.records, name=old["from"])
        self.assertEqual(answer.returncode, 0, answer.stderr)
        self.assertNotIn("stale claim #1", answer.stdout)
        self.assertNotIn("exclusive cover", answer.stdout)
        self.assertEqual([(c["id"], c["stale"]) for c in agentboard.claim_statuses(self.events(), agentboard.now())],
                         [(1, False), (2, False)])

    def test_other_stale_holder_warning_and_exclusive_cover_reminder_remain(self):
        self.old_claim(name="absent-seat")
        answer = self.call("claim", self.target, name="new-seat")
        self.assertEqual(answer.returncode, 0)
        self.assertIn("stale claim #1 by absent-seat", answer.stdout)
        self.assertIn("release-stale", answer.stdout)
        self.assertIn("holder returns", answer.stdout)

    def test_returning_overlap_remains_blocked_until_explicit_release(self):
        old = self.old_claim()
        self.assertEqual(self.call("claim", self.target, name="new-seat").returncode, 0)
        self.assertEqual(self.call("status", "Back", name=old["from"]).returncode, 0)
        before = self.ledger.read_bytes()
        for name in (old["from"], "new-seat"):
            self.assertEqual(self.call("check", self.target, name=name).returncode, 1)
            self.assertEqual(self.call(*self.append_words(), name=name).returncode, 1)
        self.assertEqual(self.target.read_bytes(), self.before)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertEqual(self.call("release", "#1", name=old["from"]).returncode, 0)
        self.assertEqual(self.call(*self.append_words(), name="new-seat").returncode, 0)


class Reporting(Fixture):
    def test_append_activity_kinds_have_friendly_labels_in_the_page_script(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is needed to run the page's script")
        declaration = re.search(r"^const LABEL = .*?;", agentboard.SCRIPT, flags=re.M | re.S)
        self.assertIsNotNone(declaration)
        answer = run_node(node, declaration.group() + "\nconsole.log(JSON.stringify(LABEL));")
        self.assertEqual(answer.returncode, 0, answer.stderr)
        labels = json.loads(answer.stdout)
        self.assertEqual({kind: labels.get(kind) for kind in ("record_prepare", "record_append", "record_resolution")},
                         {"record_prepare": "append intents", "record_append": "record appends",
                          "record_resolution": "append resolutions"})
        self.assertEqual({kind: labels.get(kind) for kind in ("msg", "read", "status", "claim", "release", "ack", "close", "clear", "switch", "retire")},
                         {"msg": "messages", "read": "reads", "status": "status lines", "claim": "claims",
                          "release": "releases", "ack": "acknowledgements", "close": "thread closes",
                          "clear": "flag clears", "switch": "model switches", "retire": "retirements"})

    def test_widget_reports_stale_count_and_maximum_holder_inactivity_without_writes(self):
        self.add("claim", "former-one", age=16, path=str(self.target))
        self.add("claim", "former-two", age=21, path=str(self.records / "other"))
        self.add("claim", "current", age=2, path=str(self.records / "current"))
        before = self.ledger.read_bytes()
        answer = self.call("widget")
        self.assertEqual(answer.returncode, 0, answer.stderr)
        self.assertIn("Owns  stale: 2, longest since last seen 21 d", answer.stdout)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertEqual(self.call("status", "Returned", name="former-two").returncode, 0)
        self.assertIn("Owns  stale: 1, longest since last seen 16 d", self.call("widget").stdout)

    def test_widget_omits_stale_summary_when_no_holder_is_stale(self):
        self.add("claim", "current", path=str(self.target))
        before = self.ledger.read_bytes()
        answer = self.call("widget")
        self.assertEqual(answer.returncode, 0)
        self.assertNotIn("Owns  stale:", answer.stdout)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_pending_first_append_shows_original_proposed_and_current_marks_read_only(self):
        original = agentboard.record_mark(self.before)
        proposed = agentboard.record_mark(self.before + self.line)
        self.add("record_prepare", "interrupted", path=str(self.target), before=original, after=proposed)
        before = self.ledger.read_bytes()
        answer = self.call("record-head", self.target)
        self.assertEqual(answer.returncode, 1)
        self.assertIn(f"original: {original['sha256']}, 1 lines", answer.stdout)
        self.assertIn(f"proposed: {proposed['sha256']}, 2 lines", answer.stdout)
        self.assertIn(f"on disk: {original['sha256']}, 1 lines", answer.stdout)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertEqual(self.target.read_bytes(), self.before)

    def test_leading_zero_claim_id_releases_only_the_selected_stale_claim(self):
        self.add("claim", "former", age=16, path=str(self.target))
        self.add("claim", "former-two", age=16, path=str(self.records / "other"))
        answer = self.call("release-stale", "#01", "--reason", "Invented cleanup")
        self.assertEqual(answer.returncode, 0, answer.stderr)
        self.assertEqual([(c["id"], c["from"]) for c in agentboard.active_claims(self.events())], [(2, "former-two")])
        self.assertEqual(self.events()[-1]["claim"], 1)

    def test_stale_claim_keeps_its_original_time_and_note_in_cli_output(self):
        old = self.add("claim", "former", age=16, path=str(self.target), note="Invented work in progress")
        answer = self.call("claims")
        self.assertEqual(answer.returncode, 0)
        self.assertIn(agentboard.when(old["ts"]), answer.stdout)
        self.assertIn("Invented work in progress", answer.stdout)

    def test_empty_all_inbox_names_the_requested_kind_and_writes_nothing(self):
        answer = self.call("inbox", "--all", "--kind", "question")
        self.assertEqual(answer.returncode, 0)
        self.assertEqual(answer.stdout.strip(), "no question messages for editor")
        self.assertFalse(self.ledger.exists())


if __name__ == "__main__":
    unittest.main()
