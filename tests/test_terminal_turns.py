import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from activity import Monitor
from guard import Countdown
from source_host import TaskSource
from test_guard import codex_header, codex_row

try:
    import zstandard
except ModuleNotFoundError:
    zstandard = None


# The last state of each blocked Codex thread in the Dec 26, 29 and 30 runs.
# Retain only lifecycle states and times relative to the start of monitoring.
REPLAYS = (
    ("Dec 26", (
        ("interrupted", -85, 5), ("interrupted", 319, 409), ("interrupted", 429, 519),
        ("interrupted", 704, 794), ("interrupted", 1702, 1791), ("interrupted", 1875, 1965),
        ("interrupted", 2105, 2195), ("interrupted", 2146, 2236), ("interrupted", 2148, 2238),
    )),
    ("Dec 29", (("failed", 1371, 1371), ("failed", 1613, 1613), ("inProgress", 1700, None))),
    ("Dec 30", (
        ("failed", 3, 157), ("interrupted", 64, 67), ("failed", 265, 265),
        ("failed", 1407, 1407), ("failed", 2222, 2222), ("failed", 2684, 2684),
        ("failed", 3196, 3196),
    )),
)


class TerminalTurnTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.codex = Path(tmp.name) / "codex"
        self.codex.mkdir()
        self.dsh = Path(tmp.name) / "dsh"
        self.now = int(time.time())
        self.opened = {"Codex": self.now - 300}
        self.monitor = Monitor(self.codex, self.dsh, self.now - 1000, self.now)
        self.state = self.codex / "state_1.sqlite"
        self.history = self.codex / "thread_history_1.sqlite"
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("CREATE TABLE threads (id TEXT, originator TEXT)")
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("""CREATE TABLE thread_turns (
                thread_id TEXT, turn_id TEXT, status TEXT, started_at INTEGER,
                completed_at INTEGER, rollout_ordinal INTEGER
            )""")

    def turn(self, index, status, started, ended):
        thread = f"10000000-0000-4000-8000-{index:012d}"
        turn = f"turn-{index}"
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("INSERT INTO threads VALUES (?, 'Codex Desktop')", (thread,))
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?, 1)",
                       (thread, turn, status, self.now + started, self.now + ended if ended is not None else None))
        return thread, turn

    def test_replay_terminal_rows_from_three_overnight_runs(self):
        for label, turns in REPLAYS:
            with self.subTest(run=label):
                with closing(sqlite3.connect(self.history)) as db, db:
                    db.execute("DELETE FROM thread_turns")
                with closing(sqlite3.connect(self.state)) as db, db:
                    db.execute("DELETE FROM threads")
                self.monitor.observed = False
                timer = Countdown(180)
                self.assertIsNone(timer.remaining(self.monitor.sample(self.opened), 0, 180))
                for index, (status, started, ended) in enumerate(turns):
                    if status != "inProgress":
                        self.turn(index, status, started, ended)
                ended = self.monitor.sample(self.opened)
                self.assertTrue(ended.observed)
                self.assertEqual(ended.attention, ())
                self.assertFalse(ended.blocked)
                self.assertEqual(timer.remaining(ended, 1, 180), 180)
                if label == "Dec 29":
                    index = len(turns) - 1
                    self.turn(index, *turns[-1])
                    self.assertIsNone(timer.remaining(self.monitor.sample(self.opened), 181, 180))
                    with closing(sqlite3.connect(self.history)) as db, db:
                        db.execute("UPDATE thread_turns SET status='completed', completed_at=? WHERE turn_id=?",
                                   (self.now + 1800, f"turn-{index}"))
                    ended = self.monitor.sample(self.opened)
                    self.assertEqual(timer.remaining(ended, 182, 180), 180)
                    self.assertEqual(timer.remaining(ended, 362, 180), 0)
                else:
                    self.assertEqual(timer.remaining(ended, 181, 180), 0)

    def test_rollout_abort_overrides_stale_in_progress_and_queue_still_blocks(self):
        thread, turn = self.turn(1, "inProgress", 1, None)
        sessions = self.codex / "sessions"
        sessions.mkdir()
        log = sessions / f"rollout-fixture-{thread}.jsonl"
        log.write_bytes(codex_header() + codex_row("task_started", self.now + 1, turn))
        self.assertEqual(self.monitor.sample(self.opened).busy, (("Codex", 1),))
        with log.open("ab") as stream:
            stream.write(codex_row("turn_aborted", self.now + 2, turn))
        self.assertFalse(self.monitor.sample(self.opened).blocked)
        with closing(sqlite3.connect(self.codex / "queue_1.sqlite")) as db, db:
            db.execute("CREATE TABLE queued_items (thread_id TEXT, id TEXT, updated_at_ms INTEGER)")
            db.execute("INSERT INTO queued_items VALUES (?, 'pending', ?)", (thread, self.now * 1000))
        self.assertEqual(self.monitor.sample(self.opened).busy, (("Codex", 1),))

    def test_external_approval_blocks_after_codex_fails(self):
        self.turn(1, "failed", 1, 2)
        worker = Mock()
        worker.request.return_value = {
            "available": True, "observed": True, "busy": 0, "attention": 1, "revision": "pending",
        }
        adapters = {"approval-fixture": TaskSource(worker)}
        timer = Countdown(180)
        waiting = self.monitor.sample(self.opened, adapters)
        self.assertEqual(waiting.attention, (("approval-fixture", 1),))
        self.assertIsNone(timer.remaining(waiting, 500, 500))
        worker.request.return_value.update(attention=0, revision="resolved")
        self.assertEqual(timer.remaining(self.monitor.sample(self.opened, adapters), 501, 500), 180)

    def test_deepseek_approval_during_turn_and_terminal_abort(self):
        if zstandard is None:
            self.skipTest("zstandard is required to write the journal fixture")
        folder = self.dsh / "sessions" / "fixture"
        folder.mkdir(parents=True)
        journal = folder / "session.v4.jsonl.zstd"
        opened = {"DeepSeek": self.now - 300}
        with journal.open("ab") as stream:
            for seq, (event, data) in enumerate((("turn/start", {"turn": 0}), ("approval/asked", {})), 1):
                row = {"type": event, "time": (self.now + seq) * 1000, "seq": seq, "data": data}
                stream.write(zstandard.compress((json.dumps(row) + "\n").encode()))
        self.assertEqual(self.monitor.sample(opened).busy, (("DeepSeek", 1),))
        with journal.open("ab") as stream:
            row = {"type": "turn/end", "time": (self.now + 3) * 1000, "seq": 3,
                   "data": {"reason": {"kind": "aborted"}}}
            stream.write(zstandard.compress((json.dumps(row) + "\n").encode()))
        self.assertFalse(self.monitor.sample(opened).blocked)
