"""Search is read-only and operates independently from the room polling cursor."""
from contextlib import closing
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from hub_store import HubStore
from server import dispatch_tool


class RoomHistoryTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "history.db"
        self.hub = HubStore(path)
        self.bridge = SimpleNamespace(hub=self.hub)

    def page(self, room="alpha", **args):
        return dispatch_tool(self.bridge, "collab_read_room",
                             {"roomId": room, "markActive": True, "history": args})

    def test_page_order_across_busy_channels(self):
        rows = []
        with closing(self.hub._connect()) as con, con:
            con.execute("BEGIN")
            for i in range(81):
                for rid in ("alpha", "beta"):
                    seq = con.execute(
                        "INSERT INTO messages(room_id,sender,sender_name,kind,title,text,ts_ms) "
                        "VALUES (?,?,?,?,?,?,?)", (rid, "user", "我", "user", "", str(i), 1)
                    ).lastrowid
                    if rid == "alpha":
                        rows.append(seq)
        records = []
        cursor = 0
        for n in (40, 40, 1):
            data = self.page(beforeSeq=cursor)
            self.assertEqual(len(data["records"]), n)
            records.extend(r["seq"] for r in data["records"])
            cursor = data["nextBeforeSeq"]
            if n == 40:
                self.hub.add_message("alpha", "user", "我", "user", "", "new arrival")
        self.assertEqual(cursor, 0)
        self.assertEqual(records, rows[::-1])

    def test_literal_filter_and_logs(self):
        for kind, text in (("user", "地图 100%_"), ("tool", "log"), ("reasoning", "log"),
                           ("assistant", "地图 100xx")):
            self.hub.add_message("alpha", "codex", "Codex", kind, "记录", text)
        self.hub.add_message("beta", "codex", "Codex", "user", "记录", "地图 100%_")
        self.assertEqual(len(self.page(query="地图")["records"]), 2)
        self.assertEqual(len(self.page(query="记录", includeLogs=True)["records"]), 4)
        self.assertEqual(len(self.page(query="codEX")["records"]), 2)
        self.assertEqual(len(self.page(query="100%_")["records"]), 1)
        self.assertEqual(self.page(query="' OR 1=1 --")["records"], [])
        self.assertEqual(self.page(query="log")["records"], [])
        self.assertEqual(len(self.page(query="log", includeLogs=True)["records"]), 2)

    def test_history_does_not_create_or_mark_rooms_or_emit_live_state(self):
        self.hub.set_last_active_room_id("default")
        self.assertEqual(self.page("unknown"), {"roomId":"unknown", "records":[], "nextBeforeSeq":0})
        self.assertIsNone(self.hub.get_room("unknown"))
        self.assertEqual(self.hub.get_last_active_room_id(), "default")
        for invalid in ({"beforeSeq": -1}, {"beforeSeq": 2**63}, {"query": "x"*161},
                        {"includeLogs": "false"}, {"query": []}):
            with self.assertRaises(ValueError):
                self.page(**invalid)
        with self.assertRaises(ValueError):
            dispatch_tool(self.bridge, "collab_read_room", {"history": {}})

if __name__ == "__main__":
    unittest.main()
