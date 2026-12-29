import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402
import session_recorder  # noqa: E402


def _assistant_line(session_id):
    return json.dumps({
        "type": "assistant",
        "uuid": "u1",
        "sessionId": session_id,
        "timestamp": "2026-07-04T17:25:21.356Z",
        "gitBranch": "main",
        "version": "1.0.0",
        "message": {
            "role": "assistant",
            "model": "claude-opus-4-8",
            "content": [{"type": "text", "text": "hello"}],
            "usage": {"input_tokens": 100, "output_tokens": 20,
                      "cache_read_input_tokens": 5},
        },
    })


class HandleSyncUsesHookTranscriptPathTests(unittest.TestCase):
    """The Stop hook payload carries the authoritative transcript_path.

    Reconstructing it from cwd (cwd.replace('/', '-')) misses the file when the
    user cd'd mid-session or the path contains characters Claude Code sanitizes
    (e.g. '_'), leaving only metadata-less placeholder prompts. handle_sync must
    prefer the path Claude Code hands it.
    """

    def setUp(self):
        # Temp DB file so handle_sync's own db.close() doesn't drop the data.
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        seed = sqlite3.connect(self.db_path)
        seed.executescript(session_recorder.SCHEMA)
        seed.close()

        def _get_db():
            db = sqlite3.connect(self.db_path)
            db.row_factory = sqlite3.Row
            db.executescript(session_recorder.SCHEMA)
            return db

        self._orig_get_db = session_recorder.get_db
        session_recorder.get_db = _get_db

        # Real transcript at a location cwd-reconstruction would never produce.
        fd, self.transcript = tempfile.mkstemp(suffix=".jsonl")
        os.close(fd)
        with open(self.transcript, "w") as f:
            f.write(_assistant_line("s1") + "\n")

    def tearDown(self):
        session_recorder.get_db = self._orig_get_db
        os.unlink(self.db_path)
        os.unlink(self.transcript)

    def test_replay_counts_usage_once_per_message_and_keeps_all_blocks(self):
        hook = {"session_id": "s1", "transcript_path": self.transcript}
        entries = []
        for uuid, message_id, request_id in [
            ("a", "m1", "r1"), ("b", "m1", "r1"), ("c", "m2", "r1"),
            ("d", "m1", "r2"), ("e", None, None), ("f", None, None),
        ]:
            entry = json.loads(_assistant_line("s1"))
            entry.update(uuid=uuid, requestId=request_id)
            entry["message"]["content"][0]["text"] = uuid
            entry["message"]["usage"]["cache_creation_input_tokens"] = 2
            if message_id:
                entry["message"]["id"] = message_id
            entries.append(entry)

        with open(self.transcript, "w") as f:
            for entry in entries:
                f.write(json.dumps(entry) + "\n")

        # Simulate existing rows that were all given usage before the fix.
        session_recorder.handle_sync(hook)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            usage = json.dumps(entries[0]["message"]["usage"])
            db.execute("UPDATE messages SET usage_json = ?", (usage,))
            db.commit()
            session_recorder.handle_sync(hook)
            session_recorder.handle_sync(hook)
            blocks = db.execute("SELECT content_text FROM messages ORDER BY sequence")
            self.assertEqual([r[0] for r in blocks], list("abcdef"))
            session = server.get_sessions(db)[0]
            self.assertEqual(session["message_count"], 6)
            self.assertEqual(session["total_output_tokens"], 100)
            now = datetime(2026, 7, 4, 18, tzinfo=timezone.utc)
            for window in server.get_usage(db, now=now, config={})["windows"].values():
                self.assertEqual(window["tokens"], {
                    "input": 500, "output": 100, "cache_write": 10, "cache_read": 25,
                })

    def test_last_usage_snapshot_wins_without_a_request_id(self):
        first = json.loads(_assistant_line("s1"))
        first["message"]["id"] = "m1"
        last = json.loads(json.dumps(first))
        last["uuid"] = "u2"
        last["message"]["usage"]["output_tokens"] = 42
        with open(self.transcript, "w") as f:
            f.write(json.dumps(first) + "\n" + json.dumps(last) + "\n")
        session_recorder.handle_sync({"session_id": "s1", "transcript_path": self.transcript})
        with closing(sqlite3.connect(self.db_path)) as db:
            rows = db.execute("SELECT usage_json FROM messages ORDER BY sequence").fetchall()
            self.assertIsNone(rows[0][0])
            self.assertEqual(json.loads(rows[1][0])["output_tokens"], 42)

    def test_reused_message_and_request_ids_are_scoped_to_one_session(self):
        for sid in ("s1", "s2"):
            with open(self.transcript, "w") as f:
                for part in ("a", "b"):
                    entry = json.loads(_assistant_line(sid))
                    entry.update(uuid=sid + part, requestId="r1")
                    entry["message"]["id"] = "m1"
                    f.write(json.dumps(entry) + "\n")
            session_recorder.handle_sync({"session_id": sid, "transcript_path": self.transcript})
        with closing(sqlite3.connect(self.db_path)) as db:
            owners = db.execute(
                "SELECT session_id, uuid FROM messages WHERE usage_json IS NOT NULL ORDER BY session_id"
            ).fetchall()
            self.assertEqual(owners, [("s1", "s1b"), ("s2", "s2b")])

    def test_assistant_turn_synced_when_cwd_would_mislocate_transcript(self):
        session_recorder.handle_sync({
            "session_id": "s1",
            # cwd that reconstructs to a bogus, nonexistent transcript dir
            "cwd": "/home/someone/workspace/nsl_tests",
            "transcript_path": self.transcript,
        })

        db = sqlite3.connect(self.db_path)
        db.row_factory = sqlite3.Row
        row = db.execute(
            "SELECT type, sequence, timestamp, usage_json, model "
            "FROM messages WHERE session_id = 's1'").fetchone()
        db.close()

        self.assertIsNotNone(row, "assistant turn was not imported")
        self.assertEqual(row["type"], "assistant")
        self.assertEqual(row["sequence"], 0)
        self.assertEqual(row["timestamp"], "2026-07-04T17:25:21.356Z")
        self.assertEqual(row["model"], "claude-opus-4-8")
        self.assertEqual(json.loads(row["usage_json"])["input_tokens"], 100)


if __name__ == "__main__":
    unittest.main()
