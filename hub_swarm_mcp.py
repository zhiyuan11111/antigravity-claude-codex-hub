#!/usr/bin/env python3
"""Lightweight stdio MCP server exposing Swarm v3.0 board primitives to Codex & Claude CLI workers.

Each Swarm worker receives `--room <room_id> --member <member_name> --db <sqlite_path>`
so every vendor (Antigravity, Claude Code CLI, Codex CLI) shares the exact same `#seq` board,
`#channel` scoping, and `@mention` wakeup doorbell.

Permission guardrail (per agreed architecture):
- Workers can read the board (`hub_read_board`), post (`hub_post_message`), park (`hub_swarm_wait`),
  and inspect status/models (`hub_swarm` action=`status`|`models`).
- Only Coordinator + User UI can `add` / `kill` / `model` / `merge` workers.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import time
from typing import Any

from hub_store import DEFAULT_DB_PATH, DEFAULT_ROOM_ID, HubStore, room_roles


_FENCE_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MENTION_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.-])@(#?[a-z0-9][a-z0-9_-]{0,31})(?![A-Za-z0-9_-])", re.IGNORECASE)
_SCREENSHOT_LINE_RE = re.compile(r"^\s*Screenshot:\s*([^|\r\n]+?)\s*(?:\|\s*(.+?))?\s*$", re.IGNORECASE | re.MULTILINE)


def parse_board_mentions(text: str) -> list[str]:
    cleaned = _FENCE_RE.sub(" ", text or "")
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    seen: set[str] = set()
    out: list[str] = []
    for m in _MENTION_TOKEN_RE.finditer(cleaned):
        tok = m.group(1).lower()
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def parse_board_screenshots(text: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for m in _SCREENSHOT_LINE_RE.finditer(text or ""):
        raw_p = m.group(1).strip().strip("`\"'")
        cap = (m.group(2) or "").strip()[:120]
        if raw_p:
            out.append({"path": raw_p, "caption": cap})
    return out[:12]


def _build_tools(default_room: str, default_member: str, *, is_coordinator: bool = False) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "name": "hub_post_message",
            "description": "向多端蜂群公共 `#seq` 留言板发帖。使用 `@成员名` / `@组名` / `@all` / `@#频道` 唤醒下一步负责人；最终交付以 `@目标 [done] <简明中文总结>` 开头；所有汇报正文必须使用简体中文。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "roomId": {"type": "string", "default": default_room},
                    "channel": {"type": "string", "default": "main"},
                    "asMember": {"type": "string", "default": default_member},
                    "text": {
                        "type": "string",
                        "description": "发帖正文（必须使用简体中文汇报，仅保留代码标识、路径、哈希与 @目标 [done] 等协议标记）。",
                    },
                },
                "required": ["text"],
            },
        },
        {
            "name": "hub_read_board",
            "description": "读取多端蜂群公共 `#seq` 留言板帖子，或传 status=true 查看成员实时游标与活跃状态诊断表。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "roomId": {"type": "string", "default": default_room},
                    "since": {"type": "integer", "minimum": 0, "default": 0},
                    "channel": {"type": "string", "description": "可选单个频道名，或传 '*' 读取全部频道。"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 300, "default": 100},
                    "status": {"type": "boolean", "default": False},
                },
            },
        },
        {
            "name": "hub_swarm_wait",
            "description": "登记挂起游标（since + mentions_only），让蜂群调度器在有新匹配帖子时以零空耗自动唤醒你。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "roomId": {"type": "string", "default": default_room},
                    "since": {"type": "integer", "minimum": 0, "default": 0},
                    "mentions_only": {"type": "boolean", "default": True},
                    "asMember": {"type": "string", "default": default_member},
                },
            },
        },
    ]
    if is_coordinator:
        tools.extend(
            [
                {
                    "name": "hub_swarm",
                    "description": "多端蜂群总指挥控制工具：支持 kickoff（按默认蓝图一键开会/派群）、add（添加并启动真实多端 Worker）、status（查全员状态与蓝图）、model（切模型）、kill（退场并清理工作树）、merge（合并 worktree 分支回主分支）、title（设蜂群标题）、done（标记结项）、interrupt（中断指定成员）、list_channels/create_channel/archive_channel。",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": [
                                    "kickoff",
                                    "add",
                                    "status",
                                    "model",
                                    "kill",
                                    "merge",
                                    "title",
                                    "done",
                                    "interrupt",
                                    "list_channels",
                                    "create_channel",
                                    "archive_channel",
                                ],
                            },
                            "roomId": {"type": "string", "default": default_room},
                            "goal": {"type": "string", "description": "kickoff 时的总目标。"},
                            "forceDirect": {"type": "boolean", "default": False},
                            "name": {"type": "string", "description": "成员名（小写字母/数字/-/_）。"},
                            "role": {"type": "string", "enum": ["worker", "verifier", "narrator", "monitor"], "default": "worker"},
                            "vendor": {"type": "string", "enum": ["codex", "claude", "antigravity"]},
                            "model": {"type": "string"},
                            "effort": {"type": "string"},
                            "workspace": {"type": "string", "enum": ["inherit", "share", "branch"]},
                            "brief": {"type": "string", "description": "公开任务简报。"},
                            "tasks": {"type": "array", "items": {"type": "string"}},
                            "n": {"type": "integer", "minimum": 1, "maximum": 6, "default": 1},
                            "channels": {"type": "array", "items": {"type": "string"}},
                            "channel": {"type": "string"},
                            "topic": {"type": "string"},
                            "title": {"type": "string"},
                            "done": {"type": "boolean", "default": True},
                            "force": {"type": "boolean", "default": False},
                            "commitMessage": {"type": "string"},
                            "reason": {"type": "string"},
                            "fork": {"type": "string"},
                        },
                        "required": ["action"],
                    },
                },
                {
                    "name": "director_get_team_state",
                    "description": "查看当前协同频道的角色分工（commander/executor）、蜂群默认蓝图、在线成员与近期消息。",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "roomId": {"type": "string", "default": default_room},
                            "msgLimit": {"type": "integer", "minimum": 1, "maximum": 40, "default": 15},
                        },
                    },
                },
            ]
        )
    return tools


def _format_status_table(hub: HubStore, room_id: str) -> str:
    members = hub.list_swarm_members(room_id, include_killed=True)
    killed_cnt = sum(1 for m in members if m["state"] == "killed")
    live = [m for m in members if m["state"] != "killed"]
    head = hub.get_swarm_board_head(room_id)
    lines = [
        f"Swarm board head: #{head} | live: {len(live)} | killed: {killed_cnt}",
        "| member | role | vendor/model | state | channels | read | last_post | parked_on |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for m in live:
        ch = ",".join(f"#{c}" for c in m["channels"])
        lp = f"#{m['lastPostSeq']}" if m["lastPostSeq"] > 0 else "—"
        pk = f"{'mentions' if m['parkedMentionsOnly'] else 'anything'}>#{m['parkedSinceSeq']}"
        lines.append(
            f"| {m['name']} | {m['role']} | {m['vendor']}/{m['model'] or 'default'} | {m['state']} | {ch} | #{m['lastReadSeq']} | {lp} | {pk} |"
        )
    return "\n".join(lines)


def _await_swarm_command(hub: HubStore, command_id: int, timeout_sec: float = 15.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        cmd = hub.get_swarm_command(command_id)
        if cmd is not None:
            st = cmd.get("status")
            if st == "done":
                return cmd.get("result") or {"ok": True, "commandId": command_id}
            if st == "failed":
                raise RuntimeError(str(cmd.get("error") or f"Swarm command #{command_id} failed"))
        time.sleep(0.15)
    return {"ok": True, "queued": True, "commandId": command_id, "note": "已入队交给蜂群调度器异步执行。"}


def handle_tool_call(
    hub: HubStore,
    name: str,
    args: dict[str, Any],
    *,
    default_room: str,
    default_member: str,
    is_coordinator: bool = False,
) -> dict[str, Any]:
    room_id = str(args.get("roomId") or default_room or DEFAULT_ROOM_ID).strip() or DEFAULT_ROOM_ID
    member = str(args.get("asMember") or default_member or "worker").strip().lower()

    if name == "hub_post_message":
        mem_row = hub.get_swarm_member(room_id, member)
        if mem_row and mem_row.get("role") == "narrator":
            raise PermissionError("Narrator members are forbidden from calling hub_post_message.")
        text = str(args.get("text") or "").strip()
        if not text:
            raise ValueError("text cannot be empty")
        ch = str(args.get("channel") or "").strip().lstrip("#").lower()
        if not ch:
            chans = (mem_row or {}).get("channels") or ["main"]
            non_main = [c for c in chans if c != "main"]
            ch = non_main[0] if non_main else "main"
        mentions = parse_board_mentions(text)
        shots = parse_board_screenshots(text)
        is_done = bool(re.search(r"\[done\]", text, re.IGNORECASE))
        author_v = str((mem_row or {}).get("vendor") or "")
        if not author_v and member == "coordinator":
            author_v = room_roles(hub.get_or_create_room(room_id))[0]
        post = hub.add_swarm_post(
            room_id,
            member,
            text,
            channel=ch,
            mentions=mentions,
            is_done=is_done,
            screenshots=shots,
            mirror_to_messages=True,
            author_vendor=author_v,
        )
        return {"ok": True, "post": post}

    if name == "hub_read_board":
        if bool(args.get("status")):
            return {
                "ok": True,
                "roomId": room_id,
                "head": hub.get_swarm_board_head(room_id),
                "table": _format_status_table(hub, room_id),
                "members": hub.list_swarm_members(room_id, include_killed=True),
            }
        mem_row = hub.get_swarm_member(room_id, member)
        ch = str(args.get("channel") or "").strip()
        see_all = bool(mem_row and mem_row.get("role") in ("coordinator", "narrator", "monitor"))
        res = hub.read_swarm_board(
            room_id,
            since=int(args.get("since") or 0),
            channel=ch or ("*" if see_all else ""),
            member_channels=None if (see_all or ch) else ((mem_row or {}).get("channels") or ["main"]),
            limit=int(args.get("limit") or 100),
        )
        if mem_row and res["posts"]:
            max_seq = max(int(p["seq"]) for p in res["posts"])
            hub.update_swarm_member(room_id, member, lastReadSeq=max(int(mem_row["lastReadSeq"]), max_seq))
        return {"ok": True, "roomId": room_id, **res}

    if name == "hub_swarm_wait":
        since_seq = max(0, int(args.get("since") or 0))
        mentions_only = bool(args.get("mentions_only", True))
        hub.update_swarm_member(
            room_id,
            member,
            parkedSinceSeq=since_seq,
            parkedMentionsOnly=mentions_only,
            lastReadSeq=since_seq,
        )
        return {
            "ok": True,
            "parked": True,
            "since": since_seq,
            "mentions_only": mentions_only,
            "note": "已挂起等待留言板唤醒；现在请直接结束本轮即可（0 空耗）。",
        }

    if name == "director_get_team_state" and is_coordinator:
        room = hub.get_or_create_room(room_id)
        cmd_v, exec_v = room_roles(room)
        msg_limit = max(1, min(int(args.get("msgLimit") or 15), 40))
        raw_msgs = hub.read_messages(room_id, after_seq=0, limit=max(msg_limit * 4, 80))
        recent = [
            {
                "seq": m.get("seq"),
                "sender": m.get("sender"),
                "kind": m.get("kind"),
                "title": m.get("title"),
                "text": str(m.get("text") or "")[:1200],
            }
            for m in raw_msgs
            if str(m.get("kind") or "") in ("user", "assistant", "plan", "relay_notice", "error")
        ][-msg_limit:]
        return {
            "ok": True,
            "roomId": room_id,
            "commander": cmd_v,
            "executor": exec_v,
            "roomName": room.get("name") or room_id,
            "cwd": room.get("cwd") or "",
            "swarmEnabled": bool(room.get("swarmEnabled")),
            "swarmTitle": room.get("swarmTitle") or "",
            "swarmBlueprint": hub.resolve_room_swarm_blueprint(room_id),
            "swarmStatusTable": _format_status_table(hub, room_id),
            "recentMessages": recent,
        }

    if name == "hub_swarm" and is_coordinator:
        act = str(args.get("action") or "status").strip().lower()
        if act == "status":
            room = hub.get_or_create_room(room_id)
            return {
                "ok": True,
                "roomId": room_id,
                "swarmEnabled": bool(room.get("swarmEnabled")),
                "swarmTitle": room.get("swarmTitle") or "",
                "swarmDone": bool(room.get("swarmDone")),
                "head": hub.get_swarm_board_head(room_id),
                "table": _format_status_table(hub, room_id),
                "members": hub.list_swarm_members(room_id, include_killed=True),
                "blueprint": hub.resolve_room_swarm_blueprint(room_id),
            }
        if act == "list_channels":
            return {"ok": True, "channels": hub.list_swarm_channels(room_id)}
        if act == "create_channel":
            ch = hub.create_swarm_channel(room_id, str(args.get("channel") or ""), topic=str(args.get("topic") or ""))
            return {"ok": True, "channel": ch, "channels": hub.list_swarm_channels(room_id)}
        if act == "archive_channel":
            ch = hub.archive_swarm_channel(room_id, str(args.get("channel") or ""))
            return {"ok": True, "channel": ch, "channels": hub.list_swarm_channels(room_id)}
        if act == "title":
            t = str(args.get("title") or "").strip()[:80]
            hub.update_room(room_id, swarmTitle=t, swarmEnabled=True)
            return {"ok": True, "title": t}
        if act == "done":
            done_flag = bool(args.get("done", True))
            hub.update_room(room_id, swarmDone=done_flag)
            return {"ok": True, "swarmDone": done_flag}
        if act == "kickoff":
            cmd_id = hub.enqueue_swarm_command(
                room_id,
                "kickoff",
                "coordinator",
                goal=str(args.get("goal") or ""),
                tasks=args.get("tasks") if isinstance(args.get("tasks"), list) else None,
                forceDirect=bool(args.get("forceDirect", False)),
            )
            return _await_swarm_command(hub, cmd_id, timeout_sec=15.0)
        if act == "add":
            wname = str(args.get("name") or "").strip().lower()
            cmd_id = hub.enqueue_swarm_command(
                room_id,
                "add",
                wname,
                name=wname,
                brief=str(args.get("brief") or ""),
                vendor=str(args.get("vendor") or ""),
                role=str(args.get("role") or "worker"),
                model=str(args.get("model") or ""),
                effort=str(args.get("effort") or ""),
                workspace=str(args.get("workspace") or ""),
                channels=args.get("channels") if isinstance(args.get("channels"), list) else None,
                tasks=args.get("tasks") if isinstance(args.get("tasks"), list) else None,
                n=int(args.get("n") or 1),
                fork=str(args.get("fork") or ""),
            )
            return _await_swarm_command(hub, cmd_id, timeout_sec=15.0)
        if act == "kill":
            wname = str(args.get("name") or "").strip().lower()
            cmd_id = hub.enqueue_swarm_command(room_id, "kill", wname, force=bool(args.get("force", False)))
            return _await_swarm_command(hub, cmd_id, timeout_sec=15.0)
        if act == "model":
            wname = str(args.get("name") or "coordinator").strip().lower()
            cmd_id = hub.enqueue_swarm_command(
                room_id,
                "model",
                wname,
                model=str(args.get("model") or ""),
                vendor=str(args.get("vendor") or ""),
                effort=str(args.get("effort") or ""),
                reason=str(args.get("reason") or ""),
            )
            return _await_swarm_command(hub, cmd_id, timeout_sec=15.0)
        if act == "merge":
            wname = str(args.get("name") or "").strip().lower()
            cmd_id = hub.enqueue_swarm_command(
                room_id, "merge", wname, commitMessage=str(args.get("commitMessage") or "")
            )
            return _await_swarm_command(hub, cmd_id, timeout_sec=15.0)
        if act == "interrupt":
            wname = str(args.get("name") or "").strip().lower()
            cmd_id = hub.enqueue_swarm_command(room_id, "interrupt", wname)
            return _await_swarm_command(hub, cmd_id, timeout_sec=10.0)
        raise ValueError(f"Unsupported hub_swarm action: {act!r}")

    raise ValueError(f"Unknown tool: {name}")


def _configure_utf8_stdio() -> None:
    """Force UTF-8 stdio on Windows so CP936/GBK locales never corrupt Chinese JSON-RPC frames."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _write_msg(obj: dict[str, Any]) -> None:
    payload = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(payload)
        buf.flush()
    else:
        sys.stdout.write(payload.decode("utf-8"))
        sys.stdout.flush()


def _iter_stdin_lines():
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        for raw_bytes in buf:
            yield raw_bytes.decode("utf-8", errors="replace")
    else:
        for raw in sys.stdin:
            yield raw


def main() -> None:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Hub Swarm stdio MCP server")
    parser.add_argument("--room", default=DEFAULT_ROOM_ID)
    parser.add_argument("--member", default="worker")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--coordinator", action="store_true", help="Expose full hub_swarm coordinator tools")
    ns = parser.parse_args()

    hub = HubStore(Path(ns.db))
    is_coord = bool(ns.coordinator)
    tools = _build_tools(ns.room, ns.member, is_coordinator=is_coord)

    for raw in _iter_stdin_lines():
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(req, dict):
            continue
        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        if method == "initialize":
            _write_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "hub-swarm-mcp", "version": "3.0.0"},
                    },
                }
            )
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _write_msg({"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}})
        elif method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                out = handle_tool_call(
                    hub, tname, targs, default_room=ns.room, default_member=ns.member, is_coordinator=is_coord,
                )
                _write_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}]},
                    }
                )
            except Exception as exc:
                _write_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                        },
                    }
                )
        elif req_id is not None:
            _write_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )


if __name__ == "__main__":
    main()
