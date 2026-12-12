"""Standalone telemetry stays local to the test database and explicitly linked Codex sessions."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import agy_bridge
from hub_store import HubStore
from token_telemetry import TokenTelemetryCollector


class StandaloneUsageTests(unittest.TestCase):
    def setUp(self):
        self.area = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"COLLAB_DESKTOP_HOME": str(self.area)}))
        self.enterContext(patch("pathlib.Path.home", return_value=self.area))
        self.hub = HubStore(self.area / "isolated.sqlite3")
        for rid in ("A", "B"):
            self.hub.get_or_create_room(rid, cwd=str(self.area))
        self.telemetry = TokenTelemetryCollector(self.area)
        self.now = int(time.time())
        self.external = []
        for name in ("_scan_claude_cli_jsonl", "_scan_ag_ide_brain_jsonl", "_find_claude_cli_jsonl_path",
                     "_sample_claude_session_stats", "_sample_ag_session_stats", "_sample_claude_context",
                     "_sample_ag_ide_context", "_probe_freshest_disk_codex_quota"):
            self.external.append(self.enterContext(patch.object(self.telemetry, name, side_effect=AssertionError(name))))
        for target in ("subprocess.Popen", "token_telemetry._read_codex_plan_expiry",
                       "claude_cli_guard.refresh_claude_oauth_quota_async", "claude_cli_guard.fetch_claude_oauth_quota",
                       "agy_bridge._fetch_agy_quota_sync", "agy_bridge._fetch_agy_models_sync"):
            self.external.append(self.enterContext(patch(target, side_effect=AssertionError(target))))
        self.enterContext(patch.object(agy_bridge, "_CACHED_AG_MODELS", None))
        self.enterContext(patch.object(agy_bridge, "_CACHED_AG_QUOTA", None))

    def tearDown(self):
        for mock in self.external:
            mock.assert_not_called()

    def thread(self, sid, amount):
        data = dict(input_tokens=amount - 1, cached_input_tokens=2, output_tokens=1, total_tokens=amount)
        event = {"timestamp": datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                 "type": "token_usage_record", "payload": {"turn_id": "turn", "usage": data,
                 "turn_token_usage": data, "thread_token_usage": data}}
        path = self.area / (sid + ".jsonl")
        path.write_text(json.dumps(event) + "\n", encoding="utf-8")
        with closing(sqlite3.connect(self.area / "state_5.sqlite")) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS threads(id TEXT, model TEXT, tokens_used INTEGER,
                       created_at INTEGER, updated_at INTEGER, rollout_path TEXT)""")
            db.execute("INSERT INTO threads VALUES (?,?,?,?,?,?)", (sid, sid, amount, self.now, self.now, str(path)))

    def summary(self, thread="", room="A"):
        return self.telemetry.get_summary(thread, room, self.hub)

    def test_new_room_never_opens_external_index_or_warms_cli(self):
        with patch("token_telemetry._open_ro_sqlite") as index, patch("threading.Thread") as worker:
            self.assertEqual(self.telemetry._list_codex_threads(force=True), [])
            self.assertEqual(self.summary("foreign")["session"]["totalTokens"], 0)
            self.assertTrue(agy_bridge.list_agy_models(blocking=True))
            self.assertTrue(agy_bridge.list_agy_models(blocking=False))
            self.assertIsNone(agy_bridge.get_agy_quota_cached())
            index.assert_not_called()
            worker.assert_not_called()

    def test_standalone_local_receipts_include_api_with_cache_and_other_providers(self):
        self.hub.update_room("A", agIdeConversationId="ignore", claudeCliSessionId="ignore")
        self.hub.record_token_ledger("A", "1", "api", "custom-llm", 20, 7, 1000, 14, session_id="s")
        self.hub.record_token_ledger("A", "2", "claude", "cl", 4, 2, 1000)
        self.hub.record_token_ledger("A", "3", "antigravity", "ag", 3, 1, 1000)
        self.hub.record_token_ledger("A", "4", "api", "old", 10, 4, 1000, ts_ms=1)
        self.hub.record_token_ledger("B", "5", "api", "second", 7, 5, 1000)
        result = self.summary()
        self.assertEqual(result["session"]["totalTokens"], 51)
        self.assertEqual(result["session"]["cachedInputTokens"], 14)
        self.assertEqual((result["todayTokens"],result["monthTokens"]), (49,49))
        api = next(row for row in result["byModelSession"] if row["model"] == "custom-llm")
        self.assertEqual((api["provider"],api["totalTokens"],api["uncachedInputTokens"]), ("api",27,6))
        self.assertEqual(sum(r["totalTokens"] for r in result["byModelMonth"]), 49)
        self.assertFalse(result["incomplete"],result["warnings"])

    def test_bound_only_index_and_session_reconciliation_across_rooms(self):
        for sid, count in (("own",25), ("worker",13), ("other",33), ("unbound",5000)):
            self.thread(sid,count)
        self.hub.update_room("A", codexThreadId="own")
        self.hub.update_room("B", codexCliSessionId="other")
        with closing(self.hub._connect()) as db, db:
            db.execute("""INSERT INTO swarm_members(room_id,name,role,vendor,session_ref,created_at_ms,updated_at_ms)
                          VALUES('A','test-agent','worker','codex','worker',10,10)""")
        self.hub.record_token_ledger("A", "1", "codex", "own", 24, 1, 1000, 2, session_id="own", turn_id="turn")
        self.hub.record_token_ledger("A", "2", "api", "m", 3, 4, 1000)
        with patch.object(self.telemetry, "_read_rollout_tail", wraps=self.telemetry._read_rollout_tail) as tail:
            a = self.summary("unbound")
            self.assertEqual(a["threadId"], "own")
            self.assertEqual(a["session"]["totalTokens"], 45)
            self.assertEqual(a["todayTokens"], 78)
            b = self.summary("own", "B")
            self.assertEqual(b["session"]["totalTokens"], 33)
            self.assertEqual(b["threadId"], "other")
            self.assertEqual(b["monthTokens"], 78)
            self.assertTrue(all("unbound" not in str(c) for c in tail.call_args_list))
        self.hub.update_room("B", codexCliSessionId="")
        self.assertEqual(self.summary("own")["monthTokens"], 45)

    def test_desktop_explicit_quota_refresh_and_plugin_behavior_remain_available(self):
        with patch.object(agy_bridge, "_fetch_agy_models_sync", return_value=[{"id":"available"}]) as models:
            self.assertEqual(agy_bridge.list_agy_models(force_refresh=True, blocking=True), [{"id":"available"}])
            models.assert_called_once()
        with patch.object(agy_bridge, "_fetch_agy_quota_sync", return_value={"left":5}) as quota:
            self.assertEqual(agy_bridge.get_agy_quota_cached(force_refresh=True, wait_sec=2), {"left":5})
            self.assertEqual(self.summary()["agQuota"], {"left":5})
            quota.assert_called_once()
        self.thread("legacy",50)
        with patch.dict(os.environ, {"COLLAB_DESKTOP_HOME":""}):
            self.assertEqual([row["id"] for row in self.telemetry._list_codex_threads()],["legacy"])
        self.assertEqual(self.telemetry._list_codex_threads(),[])
