"""Isolated leases and reattachment. The mocked console never launches a shell."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from hub_store import HubStore
from terminal_host import TerminalPool


class FakeConsole:
    def __init__(self, cwd, cols, rows):
        self.cwd = str(Path(cwd).resolve())
        self.finished = threading.Event()
        self.touched = time.monotonic()
        self.closed = False
        self.log = []

    def exchange(self, data, cols, rows):
        self.log.append(data)
        return {"ok": True, "output": data}

    def close(self):
        assert not self.closed
        self.closed = True


class Terminals(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.hub = HubStore(self.root / "local.sqlite")
        for rid in ("A","B"):
            self.hub.get_or_create_room(rid,cwd=str(self.root))
        self.enterContext(patch("terminal_host.Console", FakeConsole))
        self.pool = TerminalPool()
        self.addCleanup(self.pool.expire,shutdown=True)

    def request(self, rid="A", op="open", **fields):
        return self.pool.handle(self.hub, {"roomId":rid,"op":op,**fields})

    def test_room_shares_lease_but_each_console_has_a_private_input_stream(self):
        with patch.object(self.hub,"reserve_terminal",wraps=self.hub.reserve_terminal) as reserve:
            a, b = self.request(), self.request(newSession=True)
            reserve.assert_called_once()
        for item in [a,b]:
            self.request(op="exchange",session=item["session"],data=str(item["terminalId"]))
        self.assertEqual([s.log for _,s in self.pool.sessions.values()],[["1"],["2"]])
        self.request(op="close",session=a["session"])
        self.assertEqual(self.hub.terminal_rooms(),{"A"})
        with self.assertRaises(ValueError):
            TerminalPool().handle(self.hub, {"op":"open","roomId":"A"})
        self.request(op="close",session=b["session"])
        self.assertFalse(self.hub.terminal_rooms())

    def test_reconnect_rotates_only_selected_handle_and_listing_has_no_capabilities(self):
        a, b = self.request(), self.request(newSession=True)
        choices = self.request(op="list")["terminals"]
        self.assertEqual(len(choices),2)
        self.assertTrue(all("session" not in row for row in choices))
        self.assertNotIn("session",self.request(reconnect=True))
        with self.assertRaises(ValueError):
            self.request("B",reconnect=True,terminalId=b["terminalId"])
        resumed = self.request(reconnect=True,terminalId=b["terminalId"])
        self.assertTrue(resumed["resumed"])
        self.assertNotEqual(resumed["session"],b["session"])
        self.assertEqual(resumed["terminalId"],b["terminalId"])
        with self.assertRaises(ValueError):
            self.request(op="exchange",session=b["session"],data="stale")
        for row in [a,resumed]:
            self.assertTrue(self.request(op="exchange",session=row["session"])["ok"])

    def test_failed_extra_console_and_expiry_do_not_drop_lease_for_active_sibling(self):
        a, b = self.request(), self.request(newSession=True)
        with patch("terminal_host.Console",side_effect=OSError("launch")):
            with self.assertRaises(OSError):
                self.request(newSession=True)
        self.pool.sessions[a["session"]][1].touched -= 3700
        with patch.object(self.hub,"renew_terminal",wraps=self.hub.renew_terminal) as renew:
            self.pool.expire()
            renew.assert_called_once()
        self.assertEqual(set(self.pool.sessions),{b["session"]})
        self.assertEqual(self.hub.terminal_rooms(),{"A"})
        self.pool.sessions[b["session"]][1].finished.set()
        self.pool.expire()
        self.assertFalse(self.hub.terminal_rooms())

    def test_new_directory_requires_explicit_confirmation_for_the_old_group(self):
        self.request()
        self.request(newSession=True)
        self.request("B")
        new = self.root / "changed"
        new.mkdir()
        self.hub.update_room("A",cwd=str(new))
        pending = self.request(newSession=True)
        self.assertEqual(pending["previousCount"],2)
        self.assertTrue(self.request(closePreviousCwd=pending["previousCwd"])["closedPrevious"])
        self.assertEqual(self.hub.terminal_rooms(),{"B"})
        self.assertEqual(self.request()["cwd"],str(new))

    def test_concurrent_new_requests_obey_pool_limit_and_shutdown_releases_each_room_once(self):
        self.request("B")
        def attempt(_):
            try:
                return self.request(newSession=True)["session"]
            except ValueError:
                return ""
        with ThreadPoolExecutor(6) as pool:
            created = list(pool.map(attempt, range(14)))
        self.assertEqual(len({k for k in created if k}),11)
        self.assertEqual(len(self.pool.sessions),12)
        with patch.object(self.hub,"release_terminal",wraps=self.hub.release_terminal) as release:
            self.pool.expire(shutdown=True)
            self.assertEqual(release.call_count,2)
        self.assertFalse(self.hub.terminal_rooms())
