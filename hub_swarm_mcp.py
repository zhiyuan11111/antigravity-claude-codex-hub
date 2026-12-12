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

from swarm_council import SwarmCouncil

import argparse
import copy
import hashlib
import json
from pathlib import Path
import re
import sys
import time
from typing import Any

from swarm_flow import VERDICT, SwarmReviews, merge_snapshot, target_name, worker_readonly
from hub_store import (
    DEFAULT_DB_PATH, DEFAULT_ROOM_ID, SWARM_MAX_WORKERS, HubStore, room_roles, swarm_capacity,
)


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


_QUERIES = frozenset({"status", "list_channels", "local_commits", "merge_preview"})
_DISPATCH = _QUERIES | {"add", "kickoff", "review", "retry", "request_merge"}


def merge_request(hub: HubStore, rid: str, args: dict[str, Any], *, preview: bool,
                  generation: int | None = None) -> dict[str, Any]:
    """No merge command, approval token or UI intent is accepted through this endpoint."""
    if not rid or (args.get("name") and args.get("expectedMembers")):
        raise ValueError("请明确频道，并选择 name 单席或 expectedMembers 有序名单。")
    names = args.get("expectedMembers", [args.get("name")])
    mode = str(args.get("mergeMode") or "merge")
    if mode == "diff" and preview:
        mode = "merge"
    if mode not in ("merge", "cherry-pick"):
        raise ValueError("请使用 merge_preview 查看差异，或指定 merge / cherry-pick 发起申请。")
    plan = merge_snapshot(hub, rid, names, require_ready=not preview)
    if generation is not None and generation != plan["commanderGeneration"]:
        raise PermissionError("总指挥已交接，请重新预览。")
    plan["mergeMode"] = mode
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    if preview:
        return {"ok": True, "phase": "preview", "previewId": digest, **plan}
    if args.get("previewId") and args["previewId"] != digest:
        raise ValueError("合入名单、分支或回执已变化，请重新预览。")
    card = hub.request_swarm_approval(rid, "merge", {"mergePlan": plan})
    if not card:
        raise RuntimeError("未生成合入审批，未执行 Git 写入。")
    return {**card, "targetBranch": plan["targetBranch"], "targetHead": plan["targetHead"],
            "names": [e["name"] for e in plan["entries"]], "mergedCommits": 0,
            "note": "仅提交申请，尚未合入。请在本频道顶部「待批」核对后确认，无需逐席操作。"}


def local_commits(hub: HubStore, room_id: str, name: str = "", *,
                  members: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Report only registered handoffs (or one explicitly named seat). Never stage a preview."""
    from concurrent.futures import ThreadPoolExecutor
    from git_checkpoint_service import worker_change_report

    room = hub.get_room(room_id)
    if not room:
        raise ValueError("频道不存在。")
    if members is None:
        members = SwarmReviews(hub).members(room_id, hub.list_swarm_members(room_id, include_killed=False, ensure=False))
    selected = target_name(name) if name else ""
    seats = [m for m in members if m["role"] == "worker" and m["workspaceMode"] == "share"
             and m["state"] in ("waiting", "stopped") and not m.get("activeStartedMs")
             and m.get("reviewStatus") not in ("in_review", "approved", "merged", "superseded")
             and (m["name"] == selected if selected else
                  (m.get("lastError") or "").startswith("[handoff]") or
                  (m.get("reviewNote") or "").startswith(("[handoff]", "已本地提交 ")))]
    if selected and not seats:
        raise ValueError("未找到可核对的本频道空闲执行员工作树。")

    def inspect(m: dict[str, Any]) -> dict[str, Any]:
        entry = {"name": m["name"], "reviewStatus": m.get("reviewStatus"), "reviewer": m.get("reviewer"),
                 "phase": "needs_attention"}
        try:
            entry.update(worker_change_report(room, m))
            current = hub.get_swarm_member(room_id, m["name"])
            if not current or any(current[key] != m[key] for key in
                                  ("createdAtMs", "updatedAtMs", "state", "workspacePath", "workspaceBranch")):
                raise ValueError("成员状态已变化，请刷新后核对。")
            if entry["dirtyCount"]:
                if worker_readonly(m["role"], m["permMode"], m["vendor"], room):
                    entry["reason"] = "当前权限只读，保留变更。"
                elif entry["hasStagedOrConflicts"]:
                    entry["reason"] = "含暂存、冲突或特殊文件，需人工核对。"
                else:
                    entry["phase"] = "awaiting_local_commit"
            elif (m.get("reviewNote") or "").startswith("已本地提交 " + entry["headSha"][:12]):
                entry["phase"] = "awaiting_review"
            else:
                entry["reason"] = "当前工作树干净，请核对版本，不能把旧提交当作本轮交付。"
        except Exception as exc:
            entry["reason"] = "无法确认工作树状态：" + str(exc)[:180]
        return entry

    if len(seats) > 1:
        with ThreadPoolExecutor(max_workers=3) as pool:
            items = list(pool.map(inspect, seats))
    else:
        items = [inspect(m) for m in seats]
    pending = [m for m in items if m["phase"] == "awaiting_local_commit"]
    return {"ok": True, "roomId": room_id, "readOnly": True, "items": items,
            "pendingWorkers": len(pending), "pendingFiles": sum(i["dirtyCount"] for i in pending),
            "commitPolicy": room.get("commitPolicy", "manual"),
            "guidance": ("这些改动尚未自动提交。仅用户可在频道顶部「待提交」核对并确认本地提交。可保留未提交改动。"
                         "等待时结束本轮，不重派、不重试、不复验旧提交、不操作用户界面。"
                         if pending else "仅报告已核实的状态，提交和独立验收是两个步骤。")}


def _build_tools(default_room: str, default_member: str, *, is_coordinator: bool = False,
                 dispatch_tools: bool = False) -> list[dict[str, Any]]:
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
                                    "local_commits",
                                    "merge_preview",
                                    "request_merge",
                                    "model",
                                    "kill",
                                    "review",
                                    "retry",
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
                            "acceptanceCriteria": {"type": "string", "description": "交付和验收标准。"},
                            "reviewer": {"type": "string", "description": "review 时指派的只读验收员。"},
                            "goal": {"type": "string", "description": "kickoff 时的总目标。"},
                            "council": {"type": "boolean", "default": False,
                                        "description": "三名只读代表两轮协商后派工。传 goal、n，不与 tasks 或 forceDirect 同用。"},
                            "forceDirect": {"type": "boolean", "default": False},
                            "name": {"type": "string", "description": "成员名（小写字母/数字/-/_）。"},
                            "role": {"type": "string", "enum": ["worker", "verifier", "narrator", "monitor"], "default": "worker"},
                            "vendor": {"type": "string", "enum": ["codex", "claude", "antigravity", "api"]},
                            "model": {"type": "string"},
                            "effort": {"type": "string"},
                            "permMode": {"type": "string", "enum": ["readonly_plan", "full_access"]},
                            "workspace": {"type": "string", "enum": ["inherit", "share", "branch"]},
                            "brief": {"type": "string", "description": "公开任务简报。"},
                            "tasks": {"type": "array", "items": {"type": "string"}, "maxItems": SWARM_MAX_WORKERS},
                            "n": {
                                "type": "integer", "minimum": 1, "maximum": SWARM_MAX_WORKERS,
                                "description": "本次新增人数。add 默认 1，kickoff 默认按蓝图。指定 tasks 时按分片数派发。规划和验收成员也占席位。",
                            },
                            "channels": {"type": "array", "items": {"type": "string"}},
                            "channel": {"type": "string"},
                            "topic": {"type": "string"},
                            "title": {"type": "string"},
                            "done": {"type": "boolean", "default": True},
                            "force": {"type": "boolean", "default": False},
                            "expectedMembers": {"type": "array", "items": {"type": "string"},
                                                "description": "合入的有序席位名列表，单席可用 name。按组退场时用已预览的完整名单。"},
                            "previewId": {"type": "string", "description": "合入申请沿用 merge_preview 返回的预览编号。"},
                            "mergeMode": {"type": "string", "enum": ["diff", "merge", "cherry-pick"],
                                          "description": "预览和申请默认采用 merge。旧 merge 操作默认 diff。"},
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
    if is_coordinator:
        tools[0]["description"] = "指挥可以派单、跟进和转述结果，禁止代验收员发帖或签署结论。独立验收完成后方可结项。"
        if dispatch_tools:
            # Per-tool approvals cannot distinguish actions inside an MCP method.
            # Keep administrative operations behind a separate confirmation.
            dispatch = next(t for t in tools if t["name"] == "hub_swarm")
            admin = copy.deepcopy(dispatch)
            admin.update(name="hub_swarm_manage", description="管理操作，需单独确认。支持退场、中断、结项、模型和频道管理。合入请走 hub_swarm。")
            actions = admin["inputSchema"]["properties"]["action"]
            actions["enum"] = [name for name in actions["enum"] if name not in _DISPATCH and name != "merge"]
            dispatch["inputSchema"]["properties"]["action"]["enum"] = sorted(_DISPATCH)
            dispatch["description"] = "查询团队或频道、申请派群和添加成员、送交独立验收、申请重试。等待审批时不得宣称已启动。"
            tools.append(admin)
        dispatch = next(t for t in tools if t["name"] == "hub_swarm")
        dispatch["description"] += " local_commits 只读核对待提交交接、原分支、文件和最新版本，可用 name 查单席。提交由用户在频道顶部确认。"
        dispatch["description"] += " merge_preview 只读查合入差异，request_merge 按相同 expectedMembers 顺序提交一张频道审批卡，待批不代表已合入。"
    return tools


def _format_status_table(
    hub: HubStore, room_id: str, *, room: dict[str, Any] | None = None, members: list[dict[str, Any]] | None = None,
) -> str:
    if members is None:
        members = hub.list_swarm_members(room_id, include_killed=True)
    capacity = swarm_capacity(room or hub.get_or_create_room(room_id), members)
    killed_cnt = sum(1 for m in members if m["state"] == "killed")
    live = [m for m in members if m["state"] != "killed"]
    head = hub.get_swarm_board_head(room_id)
    lines = [
        f"Swarm board head: #{head} | live: {len(live)} | killed: {killed_cnt}",
        f"已占用 {capacity['usedWorkers']}/{capacity['maxWorkers']} 席，可新增 {capacity['availableWorkers']} 席"
        "（含规划和验收，总指挥、巡检与解说不占席）。",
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


def guard_dispatcher_post(text: str) -> None:
    if VERDICT.search(text):
        raise PermissionError("派单者不能签署验收结论。请通过交验操作转给独立只读验收员。")


def handle_tool_call(
    hub: HubStore,
    name: str,
    args: dict[str, Any],
    *,
    default_room: str,
    default_member: str,
    is_coordinator: bool = False,
    commander_vendor: str = "",
    commander_generation: int | None = None,
    member_started_ms: int | None = None,
    dispatch_tools: bool = False,
) -> dict[str, Any]:
    if dispatch_tools and name in ("hub_swarm", "hub_swarm_manage"):
        action = str(args.get("action") or "status").strip().lower()
        if (name == "hub_swarm") != (action in _DISPATCH):
            raise PermissionError("调度与管理操作必须使用各自的工具和确认流程。")
        name = "hub_swarm"
    room_id = str(args.get("roomId") or "").strip() or default_room
    if not room_id or room_id != default_room:
        raise PermissionError("蜂群工具的目标频道与当前会话不一致。")
    member = str(args.get("asMember") or default_member or "worker").strip().lower()
    if member != (default_member or "worker").strip().lower():
        raise PermissionError("蜂群成员只能以自己的身份读写留言板。")

    binding = {}
    if is_coordinator:
        bound = hub.get_room(room_id)
        if not bound or member != "coordinator":
            raise PermissionError("总指挥身份或频道无效。")
        current = room_roles(bound)[0]
        if commander_vendor and (current != commander_vendor or commander_generation != bound["commanderGeneration"]):
            raise PermissionError("总指挥已交接，原会话不可操作本频道。")
        binding = {"_commanderVendor": current, "_commanderGeneration": bound["commanderGeneration"],
                   "_relayRound": bound["relayRound"]}
    elif member_started_ms is not None:
        active = hub.get_swarm_member(room_id, member)
        if not active or active["state"] != "working" or active["activeStartedMs"] != member_started_ms:
            raise PermissionError("该成员执行轮次已结束。")

    if name == "hub_post_message":
        mem_row = hub.get_swarm_member(room_id, member)
        if mem_row and mem_row.get("role") == "narrator":
            raise PermissionError("Narrator members are forbidden from calling hub_post_message.")
        text = str(args.get("text") or "").strip()
        if not text:
            raise ValueError("text cannot be empty")
        if is_coordinator or member in ("coordinator", "user", "ag", "antigravity", "codex", "claude"):
            guard_dispatcher_post(text)
        elif VERDICT.search(text) and (member_started_ms is None or not mem_row or mem_row["role"] != "verifier"):
            raise PermissionError("只有当前轮次的独立验收员能提交验收回执。")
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
            coordination_note=is_coordinator and dispatch_tools,
        )
        return {"ok": True, "post": post}

    if name == "hub_read_board":
        if bool(args.get("status")):
            return {
                "ok": True,
                "roomId": room_id,
                "head": hub.get_swarm_board_head(room_id),
                **({"localCommits": local_commits(hub, room_id)} if is_coordinator else {}),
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
            hub.acknowledge_swarm_posts(room_id, member, res["posts"])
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
        members = hub.list_swarm_members(room_id, include_killed=True)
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
            "localCommits": local_commits(hub, room_id),
            "cwd": room.get("cwd") or "",
            "swarmEnabled": bool(room.get("swarmEnabled")),
            "swarmTitle": room.get("swarmTitle") or "",
            "swarmBlueprint": hub.resolve_room_swarm_blueprint(room_id),
            **swarm_capacity(room, members),
            "swarmStatusTable": _format_status_table(hub, room_id, room=room, members=members),
            "recentMessages": recent,
        }

    if name == "hub_swarm" and is_coordinator:
        act = str(args.get("action") or "status").strip().lower()
        if act in ("merge_preview", "request_merge") or (act == "merge" and dispatch_tools):
            preview = act == "merge_preview" or (act == "merge" and (args.get("mergeMode") or "diff") == "diff")
            return merge_request(hub, room_id, args, preview=preview, generation=bound["commanderGeneration"])
        if act == "local_commits":
            return local_commits(hub, room_id, str(args.get("name") or ""))
        if act in ("commit_worker", "commit_preview"):
            raise PermissionError("仅用户可在频道顶部核对并确认本地提交。请使用 local_commits 查询。")
        if act in ("retry", "review"):
            member_name = target_name(str(args.get("name") or ""))
            worker = hub.get_swarm_member(room_id, member_name)
            if worker and worker.get("workspaceMode") == "share" and worker["lastError"].startswith("[handoff]"):
                local = local_commits(hub, room_id, member_name)
                if local["items"][0]["phase"] != "awaiting_review":
                    return {"ok": False, "blocked": True, "localCommits": local,
                            "error": "请先核对本地交接，未发起重试或交验。"}
        if act in ("add", "kickoff", "retry"):
            approval = hub.request_swarm_approval(room_id, act, args)
            if approval is not None:
                return approval
        if act == "status":
            room = hub.get_or_create_room(room_id)
            members = SwarmReviews(hub).members(room_id, hub.list_swarm_members(room_id, include_killed=True))
            return {
                "ok": True,
                "roomId": room_id,
                "swarmEnabled": bool(room.get("swarmEnabled")),
                "swarmTitle": room.get("swarmTitle") or "",
                "council": SwarmCouncil(hub).status(room_id),
                "swarmDone": bool(room.get("swarmDone")),
                "head": hub.get_swarm_board_head(room_id),
                "localCommits": local_commits(hub, room_id, members=members),
                "pendingMerges": [p for p in hub.pending_swarm_approvals(room_id) if p["action"] == "merge"],
                **swarm_capacity(room, members),
                "table": _format_status_table(hub, room_id, room=room, members=members),
                "members": members,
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
            hub.coordinator_done(room_id, done_flag)
            return {"ok": True, "swarmDone": done_flag}
        if act == "kickoff":
            cmd_id = hub.enqueue_swarm_command(
                room_id,
                "kickoff",
                "coordinator",
                goal=str(args.get("goal") or args.get("brief") or ""),
                title=str(args.get("title") or ""),
                tasks=args.get("tasks") if isinstance(args.get("tasks"), list) else None,
                n=int(args["n"]) if args.get("n") is not None else None,
                forceDirect=bool(args.get("forceDirect", False)),
                council=args.get("council") is True,
                acceptanceCriteria=str(args.get("acceptanceCriteria") or ""), **binding,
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
                permMode=str(args.get("permMode") or ""),
                workspace=str(args.get("workspace") or ""),
                channels=args.get("channels") if isinstance(args.get("channels"), list) else None,
                tasks=args.get("tasks") if isinstance(args.get("tasks"), list) else None,
                n=int(args.get("n", 1)),
                fork=str(args.get("fork") or ""), **binding,
            )
            return _await_swarm_command(hub, cmd_id, timeout_sec=15.0)
        if act in ("review", "retry"):
            wname = target_name(str(args.get("name") or ""))
            cmd_id = hub.enqueue_swarm_command(room_id, act, wname, reviewer=str(args.get("reviewer") or ""), **binding)
            return _await_swarm_command(hub, cmd_id, timeout_sec=15.0)
        if act == "kill":
            wname = target_name(str(args.get("name") or ""))
            cmd_id = hub.enqueue_swarm_command(room_id, "kill", wname, force=bool(args.get("force", False)),
                                               expectedMembers=args.get("expectedMembers"), **binding)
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
                reason=str(args.get("reason") or ""), **binding,
            )
            return _await_swarm_command(hub, cmd_id, timeout_sec=15.0)
        if act == "merge":
            wname = str(args.get("name") or "").strip().lower()
            cmd_id = hub.enqueue_swarm_command(
                room_id, "merge", target_name(wname), mergeMode=str(args.get("mergeMode") or "diff"), **binding
            )
            return _await_swarm_command(hub, cmd_id, timeout_sec=15.0)
        if act == "interrupt":
            wname = str(args.get("name") or "").strip().lower()
            cmd_id = hub.enqueue_swarm_command(room_id, "interrupt", target_name(wname), **binding)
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


def _codex_invocation(meta: Any) -> tuple[str, str]:
    """Codex can provide the turn ID only in its nested MCP metadata."""
    if not isinstance(meta, dict):
        raise PermissionError("蜂群调用缺少有效的 Codex 会话信息。")
    details = meta.get("x-codex-turn-metadata") or {}
    if isinstance(details, str):
        details = json.loads(details)
    if not isinstance(details, dict):
        raise PermissionError("Codex 轮次信息无效。")

    def identity(key: str, nested: str) -> str:
        direct = str(meta.get(key) or "").strip()
        value = str(details.get(nested) or "").strip()
        if direct and value and direct != value:
            raise PermissionError("Codex 线程或轮次信息不一致。")
        return direct or value

    return identity("threadId", "thread_id"), identity("turnId", "turn_id")


def main() -> None:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Hub Swarm stdio MCP server")
    parser.add_argument("--room", default=DEFAULT_ROOM_ID)
    parser.add_argument("--codex-thread-context", action="store_true")
    parser.add_argument("--member", default="worker")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--coordinator", action="store_true", help="Expose full hub_swarm coordinator tools")
    parser.add_argument("--dispatch-tools", action="store_true", help="Separate Codex dispatch from administrative actions")
    parser.add_argument("--commander-vendor", default="")
    parser.add_argument("--commander-generation", type=int)
    parser.add_argument("--member-started-ms", type=int)
    ns = parser.parse_args()
    if ns.coordinator and not ns.codex_thread_context and (
        ns.commander_vendor not in ("claude", "codex", "antigravity", "api") or ns.commander_generation is None
    ):
        parser.error("固定总指挥会话缺少身份绑定，请从当前频道重新启动。")

    hub = HubStore(Path(ns.db))
    is_coord = bool(ns.coordinator)
    tools = _build_tools(ns.room, ns.member, is_coordinator=is_coord, dispatch_tools=ns.dispatch_tools)
    if ns.codex_thread_context:
        for tool in tools:
            tool["inputSchema"]["properties"]["roomId"].pop("default", None)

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
                bound_room = ns.room
                if ns.codex_thread_context:
                    thread_id, turn_id = _codex_invocation(params.get("_meta"))
                    bound_room = hub.codex_mcp_room(thread_id, turn_id)
                    room = hub.get_room(bound_room)
                    if not room or room_roles(room)[0] != "codex":
                        raise PermissionError("Codex 当前不是该频道的总指挥。")
                    if ns.dispatch_tools and not (
                        tname in ("hub_read_board", "director_get_team_state")
                        or (tname == "hub_swarm" and str(targs.get("action") or "status") in _QUERIES)
                    ):
                        owner = hub.get_codex_turn_ownership(thread_id, turn_id)
                        task = hub.get_task(owner["task_id"]) if owner and owner["task_id"] else None
                        if (not turn_id or not task or owner["room_id"] != bound_room
                                or task["roomId"] != bound_room or task["target"] != "codex"
                                or task["kind"] not in ("coordinate", "orchestrate")
                                or task["status"] not in ("in_progress", "running")
                                or task["relayRound"] != room["relayRound"]):
                            raise PermissionError("仅当前频道有效的总指挥调度轮次可发帖、派单或管理蜂群。")
                out = handle_tool_call(
                    hub, tname, targs, default_room=bound_room, default_member=ns.member, is_coordinator=is_coord,
                    commander_vendor="codex" if ns.codex_thread_context else ns.commander_vendor,
                    commander_generation=room["commanderGeneration"] if ns.codex_thread_context else ns.commander_generation,
                    member_started_ms=ns.member_started_ms,
                    dispatch_tools=ns.dispatch_tools,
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
