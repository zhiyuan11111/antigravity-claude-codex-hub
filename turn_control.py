"""Desktop approvals for each independent worker turn, in the existing room queue."""
from contextlib import closing
import json
import uuid
import hashlib
from hub_store import now_ms


def set_commit_policy(hub, rid, policy):
    """Only new turns can consume this setting. Do not change approvals or process existing work."""
    if policy not in ("manual", "auto", "auto_review"):
        raise ValueError("未知本地提交方式。")
    with closing(hub._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        room, _ = hub._swarm_binding(db, rid)
        if room["commitPolicy"] != policy:
            db.execute("""UPDATE rooms SET swarm_commit_policy=?,
                          swarm_commit_generation=swarm_commit_generation+1,updated_at_ms=? WHERE id=?""",
                       (policy, now_ms(), rid))
    return {"ok": True, "room": hub.get_room(rid)}


def set_policy(hub, rid, policy, *, expected=None):
    """Apply a channel policy to new work. A policy edit never consumes a request."""
    if policy not in ("auto", "critical", "step"):
        raise ValueError("未知审批策略。")
    kept = 0
    with closing(hub._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        room, before = hub._swarm_binding(db, rid)
        if expected is not None and room["dispatchPolicy"] != expected:
            raise ValueError("频道审批方式已变更，请刷新后重试。")
        if room["dispatchPolicy"] != policy:
            ts = now_ms()
            db.execute("""UPDATE rooms SET swarm_step_confirm=?,ag_orchestrate_mode=?,updated_at_ms=? WHERE id=?""",
                       (int(policy=="step"),"auto_orchestrate" if policy=="auto" else "confirm_before_dispatch",ts,rid))
            _, after = hub._swarm_binding(db, rid)
            # Carry over only valid cards from the exact previous binding. Do not
            # renew their lifetime, alter payloads or turn an approval into a job.
            kept = db.execute("""UPDATE swarm_approvals SET binding=?
                                 WHERE room_id=? AND binding=? AND created_at_ms>=?""",
                              (after, rid, before, ts-86400000)).rowcount
            # The planner can be mid-reply, or its proposed tasks already on a card.
            # Retain an outstanding manual decision even if future work is automatic.
            rows = db.execute("""SELECT plan_id,request_json,status FROM swarm_plans
                              WHERE room_id=? AND status IN ('pending','awaiting_approval','approved','dispatched')""",
                              (rid,)).fetchall()
            for row in rows:
                plan = json.loads(row["request_json"])
                if plan.get("binding") != before or plan.get("round") != room["relayRound"]:
                    continue
                plan["binding"] = after
                if row["status"] != "dispatched" and room["dispatchPolicy"] != "auto":
                    plan["manualDispatch"] = True
                db.execute("UPDATE swarm_plans SET request_json=? WHERE room_id=? AND plan_id=?",
                           (json.dumps(plan, ensure_ascii=False), rid, row["plan_id"]))
    return {"ok": True, "policy": policy, "keptPending": kept}


def signature(db, rid, name):
    member = db.execute("SELECT * FROM swarm_members WHERE room_id=? AND name=?", (rid, name)).fetchone()
    if not member or member["state"] == "killed":
        raise ValueError("成员已退场。")
    body = {k:member[k] for k in member.keys() if k not in ("updated_at_ms","last_error","quota_error","retry_after_ms")}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def queue_if_needed(engine, hub, room_id, member_name, args):
    if args.get("private_id"):
        return False
    with closing(hub._connect()) as db, db:
        if not db.execute("SELECT 1 FROM rooms WHERE id=? AND swarm_step_confirm=1",(room_id,)).fetchone():
            # A queued per-turn approval still owns its wake after switching to auto.
            held = db.execute("""SELECT binding FROM swarm_approvals WHERE room_id=? AND action='turn'
                              AND json_extract(payload,'$.name')=? AND created_at_ms>=?""",
                              (room_id, member_name, now_ms()-86400000)).fetchall()
            return bool(held) and hub._swarm_binding(db, room_id)[1] in {row[0] for row in held}
        db.execute("BEGIN IMMEDIATE")
        room,binding=hub._swarm_binding(db,room_id)
        if room["dispatchPolicy"]!="step":
            return False
        if not room.get("swarmEnabled") or room.get("swarmDone"):
            raise ValueError("本轮已结束。")
        row = db.execute("SELECT * FROM swarm_members WHERE room_id=? AND name=?", (room_id,member_name)).fetchone()
        if not row or row["state"]=="killed":
            raise ValueError("成员已退场。")
        if row["role"] in ("narrator","monitor"):
            return False
        wakes=[r[0] for r in db.execute("SELECT seq FROM swarm_pending_wakes WHERE room_id=? AND member_name=? ORDER BY seq",(room_id,member_name))]
        stamp=signature(db,room_id,member_name)
        old=db.execute("SELECT id,payload,created_at_ms,binding FROM swarm_approvals WHERE room_id=? AND action='turn' AND json_extract(payload,'$.name')=?",(room_id,member_name)).fetchall()
        for pending in old:
            if (pending["binding"]==binding and now_ms()-pending["created_at_ms"]<86400000
                    and json.loads(pending["payload"])["_signature"]==stamp):
                return True
            db.execute("DELETE FROM swarm_approvals WHERE id=?",(pending["id"],))
        goal = args.get("custom_prompt") or (row["brief"] if args["startup"] else "继续处理待收的点名")
        if wakes and not args.get("startup") and not args.get("custom_prompt"):
            goal = "\n".join(r[0] for r in db.execute("""SELECT b.text FROM swarm_board_posts b JOIN swarm_pending_wakes w
                     ON w.room_id=b.room_id AND w.seq=b.seq WHERE w.room_id=? AND w.member_name=? ORDER BY b.seq""",(room_id,member_name)))
        data={"name":member_name,"goal":goal,"vendor":row["vendor"],"model":row["model"],"role":row["role"],
              "workspace":row["workspace_mode"],"permMode":row["perm_mode"],"_turn":args,"_signature":stamp,"_wakes":wakes}
        db.execute("INSERT INTO swarm_approvals VALUES (?,?,?,?,?,?)",
                   (uuid.uuid4().hex,room_id,"turn",json.dumps(data,ensure_ascii=False),binding,now_ms()))
        db.execute("UPDATE rooms SET updated_at_ms=? WHERE id=?",(now_ms(),room_id))
    return True


def resolve_turn(db,rid,data,approve):
    name=data["name"]
    if approve:
        wakes=[r[0] for r in db.execute("SELECT seq FROM swarm_pending_wakes WHERE room_id=? AND member_name=? ORDER BY seq",(rid,name))]
        if data["_signature"]!=signature(db,rid,name) or (not data["_turn"]["startup"] and wakes!=data["_wakes"]):
            db.execute("DELETE FROM swarm_approvals WHERE action='turn' AND room_id=? AND json_extract(payload,'$.name')=?", (rid,name))
            data["_invalid"]=True
    else:
        db.executemany("DELETE FROM swarm_pending_wakes WHERE room_id=? AND member_name=? AND seq=?",
                       [(rid,name,seq) for seq in data["_wakes"]])
        db.execute("""UPDATE swarm_members SET last_error='该轮已拒绝',state='stopped' WHERE room_id=? AND name=?
                      AND state IN ('waiting','stopped')""",(rid,name))
