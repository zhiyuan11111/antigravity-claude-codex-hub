"""CLI resume receipts and a rollout with non-identical lifetime counters."""
from contextlib import closing
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from codex_cli_bridge import CodexCliBridge, _CliRun
from hub_store import HubStore


def units(n):
    return {"input_tokens": n * 100, "cached_input_tokens": n * 80, "output_tokens": n * 20,
            "total_tokens": n * 120}


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"COLLAB_DESKTOP_HOME": str(self.root)}))
        self.enterContext(patch("pathlib.Path.home", return_value=self.root))
        self.hub = HubStore(self.root / "sample.db")
        self.hub.get_or_create_room("A", cwd=str(self.root))
        self.hub.update_room("A", codexCliSessionId="sid")
        self.cli = CodexCliBridge(self.hub, self.root)
        self.t = self.cli.telemetry
        self.path = self.root / "mock.jsonl"
        self.now = int(time.time())
        with closing(sqlite3.connect(self.root / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,model,tokens_used,created_at,updated_at,rollout_path)")
            db.execute("INSERT INTO threads VALUES ('sid','m',0,?,?,?)", (self.now,self.now,str(self.path)))

    def append(self, turn, total, cli, last, turn_total, delay=0, reverse=False):
        def event(kind, offset, **data):
            ts = datetime.fromtimestamp(self.now + offset, timezone.utc).isoformat()
            return json.dumps(dict(timestamp=ts, type=kind, payload=data)) + "\n"
        direct = event("token_usage_record", -delay, turn_id=turn, model="m",
                       usage=units(last), turn_token_usage=units(turn_total), thread_token_usage=units(total))
        mirror = event("event_msg", 0, type="token_count",
                       info=dict(last_token_usage=units(last), total_token_usage=units(cli)))
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(event("turn_context", -delay, turn_id=turn, model="m"))
            fh.write(mirror + direct if reverse else direct + mirror)

    def run_resume(self, gross=6):
        st = self.cli._get_state("A", "worker")
        run = st.run = _CliRun("task", "worker", self.now * 1000)
        run.session_id = "sid"
        events = [{"type":"thread.started","thread_id":"sid"},{"type":"turn.completed","usage":units(gross)}]
        process = Mock(stdin=io.StringIO(),stderr=io.StringIO(),stdout=io.StringIO("\n".join(map(json.dumps, events))))
        process.wait.return_value = process.poll.return_value = 0
        with patch("subprocess.Popen", return_value=process):
            self.cli._run_worker(st,run,"A",str(self.root),["mock"],"q","implement",False,True,Mock())

    def test_delayed_counter_mirrors_different_offsets_and_identical_calls(self):
        self.append("first", 5, 4, 5, 5)
        self.append("second", 6, 5, 1, 1, delay=7)
        self.append("second", 7, 6, 1, 2, delay=3)
        calls = self.t._codex_usage_records(str(self.path))
        self.assertEqual([c["total_tokens"] for c in calls],[600,120,120])
        self.assertEqual(self.t.get_rollout_tail_info("sid")["latestTurnUsage"]["total_tokens"], 240)
        self.run_resume()
        row = self.hub.list_token_ledger()[0]
        self.assertEqual((row["turnId"],row["totalTokens"],row["outputTokens"]),("second",240,40))
        with closing(self.hub._connect()) as db:
            self.assertEqual(tuple(db.execute("SELECT turn_id,total_tokens FROM token_ledger").fetchone()),("second",240))
        result = self.t.get_summary("sid","A",self.hub)
        self.assertEqual(result["session"]["totalTokens"],840)
        self.assertEqual(result["byModelSession"][0]["totalTokens"],840)

    def test_receipt_before_rollout_is_pending_then_matches(self):
        self.run_resume()
        row = self.hub.list_token_ledger()[0]
        self.assertTrue(row["pending"])
        self.assertEqual(row["totalTokens"],0)
        self.append("first",5,4,5,5)
        self.append("second",7,6,2,2)
        self.assertEqual(self.hub.get_task_token_map("A")["task"]["totalTokens"],240)
        self.assertFalse(self.hub.list_token_ledger()[0]["pending"])

    def test_old_snapshot_and_wrong_session_never_mix(self):
        self.append("previous",4,4,4,4)
        self.append("current",7,6,2,2,reverse=True)
        for sid in ("sid","elsewhere"):
            self.hub.record_token_ledger("A",sid,"codex","m",600,120,2000,480,session_id=sid)
        result = self.hub.get_task_token_map("A")
        self.assertEqual((result["sid"]["totalTokens"],result["sid"]["tokPerSec"]),(240,20))
        self.assertEqual(result["elsewhere"]["totalTokens"],720)

    def test_outside_time_window_is_not_auto_matched(self):
        self.append("first",4,4,4,4)
        self.append("second",7,6,2,2)
        self.hub.record_token_ledger("A","task","codex","m",600,120,2000,480,session_id="sid",ts_ms=1)
        self.assertEqual(self.hub.list_token_ledger()[0]["totalTokens"],720)
