"""Private read-only operator questions, kept outside the shared board and member session."""
from __future__ import annotations

from contextlib import closing
import json

from hub_store import HubStore, now_ms


class SwarmPrivate:
    def __init__(self, hub: HubStore):
        self.hub = hub
        with closing(hub._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS swarm_private_messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT,room_id TEXT NOT NULL,name TEXT NOT NULL,
                request TEXT NOT NULL,reply TEXT NOT NULL DEFAULT '',error TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',created_at_ms INTEGER NOT NULL,binding TEXT NOT NULL)""")
            db.execute("""CREATE INDEX IF NOT EXISTS swarm_private_queue
                          ON swarm_private_messages(room_id,status,name,id)""")

    def _binding(self, db, rid: str, name: str) -> str:
        room, identity = self.hub._swarm_binding(db, rid)
        member = db.execute("""SELECT vendor,model,effort,role,perm_mode,created_at_ms
                               FROM swarm_members WHERE room_id=? AND name=? AND state!='killed'
                               AND role IN ('worker','verifier')""", (rid, name)).fetchone()
        if not member or not room["swarmEnabled"] or room["swarmDone"]:
            raise ValueError("只允许与本轮在场的执行、规划或验收成员私聊。")
        return json.dumps([identity, list(member)])

    def send(self, rid: str, name: str, text: str) -> dict:
        if not 1 <= len(text.strip()) <= 12000:
            raise ValueError("私聊内容需要 1 至 12000 字。")
        with self.hub._swarm_write(rid) as db:
            binding = self._binding(db, rid, name)
            prior = db.execute("""SELECT COUNT(*) FROM swarm_private_messages WHERE room_id=? AND name=?
                                  AND status IN ('pending','running')""", (rid, name)).fetchone()[0]
            if prior >= 10:
                raise ValueError("该成员已有十条私聊排队，请等待。")
            mid = db.execute("""INSERT INTO swarm_private_messages(room_id,name,request,created_at_ms,binding)
                              VALUES(?,?,?,?,?)""", (rid, name, text.strip(), now_ms(), binding)).lastrowid
        return {"ok": True, "id": mid, "queued": True}

    def history(self, rid: str, name: str) -> dict:
        with closing(self.hub._connect()) as db:
            rows = db.execute("""SELECT id,name,request,reply,status,created_at_ms AS createdAtMs,error
                                 FROM swarm_private_messages WHERE room_id=? AND name=? ORDER BY id DESC LIMIT 100""",
                              (rid, name))
            return {"ok": True, "messages": list(reversed([dict(r) for r in rows]))}

    def pending(self, rid: str) -> set[str]:
        with self.hub._reading() as db:
            rows = list(db.execute("""SELECT q.id,q.name,q.status,q.created_at_ms,m.state
                   FROM swarm_private_messages q LEFT JOIN swarm_members m ON q.room_id=m.room_id AND q.name=m.name
                   WHERE q.room_id=? AND q.status IN ('pending','running')""", (rid,)))
        names = set()
        expired = []
        for mid, name, status, ts, state in rows:
            if not state or state == "killed" or now_ms()-ts > 1800000 or (status == "running" and state != "working"):
                expired.append((mid, status))
            elif status == "pending" and state in ("waiting", "stopped"):
                names.add(name)
        if expired:
            with closing(self.hub._connect()) as db, db:
                db.executemany("""UPDATE swarm_private_messages SET status='failed',error='已过期、成员退场或运行中断。'
                                  WHERE id=? AND status=?""", expired)
        return names

    def claim(self, rid: str, name: str) -> tuple[int, str] | None:
        with self.hub._swarm_write(rid) as db:
            row = db.execute("""SELECT * FROM swarm_private_messages WHERE room_id=? AND name=?
                             AND status='pending' ORDER BY id LIMIT 1""", (rid,name)).fetchone()
            if not row:
                return None
            if row["binding"] != self._binding(db, rid, name) or now_ms()-row["created_at_ms"] > 1800000:
                db.execute("UPDATE swarm_private_messages SET status='failed',error='身份或权限已变化。' WHERE id=?", (row["id"],))
                return None
            db.execute("UPDATE swarm_private_messages SET status='running' WHERE id=?", (row["id"],))
            history = list(db.execute("""SELECT request,reply FROM swarm_private_messages
                         WHERE room_id=? AND name=? AND status='answered' AND binding=? AND id<? ORDER BY id DESC LIMIT 3""",
                         (rid,name,row["binding"],row["id"])))
            context = json.dumps([dict(r) for r in reversed(history)], ensure_ascii=False)[-12000:]
            return row["id"], (f"你是 {name}，本轮为用户私聊，独立只读答疑。禁止发板、转发、调用其他成员、修改项目。"
                               f"仅返回答复正文，不使用交单协议。以下历史仅供参考。\n{context}\n用户问题\n{row['request']}")

    def finish(self, rid: str, mid: int, reply: str, error: str = "") -> None:
        with closing(self.hub._connect()) as db, db:
            db.execute("""UPDATE swarm_private_messages SET status=?,reply=?,error=?
                       WHERE id=? AND room_id=? AND status='running'""",
                       ("failed" if error else "answered", "" if error else reply, error, mid, rid))

    def cancel(self, rid: str, name: str) -> None:
        with closing(self.hub._connect()) as db, db:
            db.execute("""UPDATE swarm_private_messages SET status='failed',error='私聊已中断。'
                          WHERE room_id=? AND name=? AND status IN ('pending','running')""", (rid,name))
