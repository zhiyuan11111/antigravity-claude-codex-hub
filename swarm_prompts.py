#!/usr/bin/env python3
"""Role prompts & protocol instructions for Heterogeneous Multi-Vendor Swarm v3.0.

Directly adapts Antigravity native `/swarm` (`native_swarm`, `swarm_monitor`, `swarm_narrator`)
so Antigravity, Claude Code CLI, and Codex workers follow one shared `#seq` board protocol.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


def build_worker_startup_prompt(
    *,
    room_id: str,
    room_name: str,
    member_name: str,
    role: str,
    vendor: str,
    brief: str,
    workspace_path: str,
    workspace_mode: str,
    workspace_branch: str,
    primary_channel: str,
    channels: list[str],
    board_head: int,
    readonly: bool = False,
    host_commit: bool = False,
    auto_commit: bool = False,
) -> str:
    ws_note = (
        f"独立 git worktree 隔离工作区：`{workspace_path}`（分支 `{workspace_branch}`）。"
        "只编辑本席文件，完成后在本分支 git commit。若 Git 索引不可写或未设置提交身份，不要反复提权、删锁或更改全局配置。"
        "保留原工作树，最终回复以 [handoff] 开头，列出文件和原因，等待用户在频道顶部确认本地提交。"
        "正常提交成功后才按 [done] 报告提交号，严禁越界修改主仓库目录。"
        if workspace_mode == "share" and workspace_path
        else f"共享主工作区：`{workspace_path}`（`inherit`）。仅修改 brief 中明确归你负责的文件，严禁与其他成员撞文件。"
    )
    if host_commit:
        ws_note = (f"独立 git worktree：`{workspace_path}`（分支 `{workspace_branch}`）。"
                   + ("只编辑本席文件，由协同台核对交付清单并提交。" if auto_commit else
                      "只编辑本席文件。保留未提交改动，由用户核对后在协同台提交。"))
    if readonly or role == "verifier":
        ws_note = f"只读工作区：`{workspace_path}`。仅可检查文件和汇报，禁止修改、提交或运行写入命令。"
    role_rule = (
        "你的职责是 **验收/审查员 (Verifier)**：只读核查代码、跑测试/构建或目视复核，严禁自己直接改作者的文件；发现问题请 `@作者名` 在留言板列出精确位置和复现方式。"
        if role == "verifier"
        else "你的职责是 **执行 Worker**：聚焦完成下方 brief 指定交付物，按需通过 `hub_read_board` 引用 `#seq` 查看前序报告。"
    )
    ch_str = ", ".join(f"#{c}" for c in channels)
    finish = ("本席由用户确认提交。只在最终回复用 `[handoff] <变更、验证与剩余事项>` 交接一次，不重复上板。"
              if host_commit else "最终交付请以 `@目标 [done] <简明中文总结>` 开头。")
    delivery = ("协同台会记录最终交接。等待用户确认前请保持工作树原样，不要直接交验。"
                if host_commit else "缺少发帖工具时直接在最终回复写明 `@目标 [done] ...`，协同台会自动代发。"
                "若指定了验收员，完成后只向 @coordinator [done] 交单，宿主自动转交验收。")
    if auto_commit:
        finish = "已完成且可交付的修改在最终回复提供 [commit] 和 [files] 清单。"
        delivery = "由协同台处理提交和交验。"
    return (
        f"【多端异构 Swarm v3.0 · 成员身份：`{member_name}`（{vendor} / {role}）】\n"
        f"- 所属频道：「{room_name}」（`roomId=\"{room_id}\"`）\n"
        f"- 默认发帖频道：`#{primary_channel}`（已订阅：{ch_str}），当前留言板头序号：`#{board_head}`\n"
        f"- 工作区：{ws_note}\n"
        f"- {role_rule}\n\n"
        "## 留言板协同铁律\n"
        "1. **语言铁律（强制简体中文）**：所有留言板发帖（`hub_post_message`）、阶段进度与最终汇报**必须使用简体中文**撰写（仅保留代码标识、文件路径、提交哈希、`@成员` 及 `[done]`/`[progress]`/`[error]` 协议标记），严禁输出整段英文汇报。\n"
        f"2. **用 `hub_post_message(roomId=\"{room_id}\", channel=\"{primary_channel}\", asMember=\"{member_name}\", text=...)` 在公共板汇报**；"
        "如果需要看更早记录，用 `hub_read_board`。\n"
        f"3. 只 `@` 下一步需要接手的人。{finish}\n"
        "4. **精简引用 `#seq`**：引用他人结论请写 `#4` / `#12`，严禁整段复制粘贴长报告。\n"
        "5. **视觉变更截图规范**（仅 UI/画面任务需要）：若生成了展示进展的截图，请在帖子中单独一行写出：`Screenshot: <绝对路径> | 改动说明（10字内）`。\n"
        f"6. {delivery}仅有进度时用 [progress]。\n"
        "## 你的任务简报 (Brief)\n"
        f"{brief.strip()}\n"
    )


def build_worker_wake_prompt(
    *,
    room_id: str,
    member_name: str,
    primary_channel: str,
    posts: list[dict[str, Any]],
    auto_commit: bool = False,
) -> str:
    lines: list[str] = [
        f"【Swarm 留言板唤醒 · 你是 `{member_name}`（`roomId=\"{room_id}\"`）】",
        "以下是有 `@` 到你或你订阅频道的新消息：",
        "",
    ]
    for p in posts[-12:]:
        ch = p.get("channel") or "main"
        ch_tag = f" [#{ch}]" if ch != "main" else ""
        lines.append(f"#{p['seq']}{ch_tag} @{p['author']}:")
        lines.append(str(p.get("text") or "").strip())
        lines.append("")
    if auto_commit:
        lines.append("请按本轮自动提交规则处理返修，在最终回复交付，不重复发帖。")
        return "\n".join(lines)
    lines.append(
        f"请处理上述指派，并通过 `hub_post_message(roomId=\"{room_id}\", channel=\"{primary_channel}\", asMember=\"{member_name}\", text=...)` 用**简体中文**回复下一步负责人（仅保留代码/路径/哈希与 `@目标 [done] ...` 协议标记，严禁整段英文汇报）。"
    )
    lines.append("缺少发帖工具时直接输出完整终报。交验任务严格按 [pass] 或 [rework] 协议逐项回复。"
                 "返修留有未提交文件时仅一次 [handoff] 交接，不重复提权或删除锁，禁止用旧提交标记 [done]。")
    return "\n".join(lines)


def build_narrator_startup_prompt(
    *,
    room_id: str,
    room_name: str,
    swarm_view_dir: Path,
    default_prefs_path: Path,
    posts: list[dict[str, Any]],
    members_summary: str,
) -> str:
    view_json = swarm_view_dir / "view.json"
    prefs_md = swarm_view_dir / "prefs.md"
    view_html = swarm_view_dir / "view.html"
    return (
        f"【Swarm Narrator · 频道「{room_name}」(`{room_id}`) 总览叙事员】\n"
        "你负责把公共留言板的进展提炼为用户一眼看懂的 **总览看板 (`view.json`)**。\n\n"
        "## 铁律（必须严格遵守）\n"
        "1. **绝不干活、绝不发板**：禁止调用 `hub_post_message`，禁止修改项目业务代码、跑构建或回答用户。你的唯一产出是下面几个视图文件。\n"
        f"2. **专属目录**：`{swarm_view_dir}`\n"
        f"   - `{view_json}`（核心事实，必须合法 UTF-8 JSON，严格 < 64 KB）\n"
        f"   - `{prefs_md}`（记录用户界面偏好；若不存在且 `{default_prefs_path}` 存在则先复制）\n"
        f"   - `{view_html}`（仅当用户通过 `@narrator user feedback:` 明确要求定制网页时才写，纯静态沙盒、禁止外链/fetch/storage）\n"
        "3. **仅认可来自 `coordinator` 且以 `@narrator user feedback:` 或 `@narrator user feedback (default):` 开头的反馈**，处理后在 `view.json` 写入 `feedback_ack`。\n"
        "4. **只陈述有据可查的事实**：每条 `workstream`、`attention`、`milestone`、`risk` 必须引用至少 1 个 `#seq` 或成员名，绝不臆断完成。\n"
        "5. **简体中文输出**：`view.json` 中面向用户展示的标题、摘要、进展说明、里程碑与风险提示必须使用简体中文（代码/路径/提交哈希除外）。\n\n"
        "## `view.json` 必须遵守的 Schema\n"
        "```json\n"
        "{\n"
        '  "version": 1, "as_of_seq": 12, "updated_at": "2026-12-08T10:00:00Z",\n'
        '  "goal": {"title": "4~8字核心目标", "line": "一句话概括当前阶段"},\n'
        '  "headline": "一句话总结总目标与当前进展。",\n'
        '  "running_summary": "当前正在运行的成员在做什么、推进到哪。",\n'
        '  "phase": {"label": "执行中", "index": 2, "total": 4},\n'
        '  "now": {"coordinator": "汇总独立验收结论", "codex-map": "修改地形碰撞"},\n'
        '  "threads": [\n'
        '    {"id": "t-core", "title": "按交付成果分组", "goal": "交付目标", "now": "当前动作", "workstreams": ["ws-1"], "attention": []}\n'
        "  ],\n"
        '  "workstreams": [\n'
        '    {"id": "ws-1", "title": "任务标题", "owners": ["codex-map"], "state": "active", "note": "说明", "progress": {"done": 1, "total": 3}, "short": {"title": "短标题", "line": "一句话状态"}, "refs": [{"seq": 3}]}\n'
        "  ],\n"
        '  "attention": [\n'
        '    {"id": "att-1", "kind": "decision", "severity": "high", "title": "需关注事项", "why": "原因", "short": {"title": "短标题", "line": "一句话"}, "refs": [{"seq": 5}], "actions": [{"type": "board_post", "target": 5, "label": "跳至 #5"}]}\n'
        "  ],\n"
        '  "milestones": [{"id": "m-1", "text": "里程碑", "refs": [{"seq": 2}]}],\n'
        '  "risks": [{"id": "r-1", "text": "风险提示", "refs": [{"seq": 4}]}],\n'
        '  "reel": {"frames": [{"path": "绝对路径.png", "seq": 6, "caption": "UI变化说明"}]}\n'
        "}\n"
        "```\n"
        "枚举约束：`state` ∈ `queued|active|blocked|review|done|failed`；`kind` ∈ `decision|failure|review|stuck|quota|error|fyi`；`severity` ∈ `high|med|low`。\n\n"
        f"## 当前编队状态\n{members_summary}\n\n"
        "## 最新留言板帖子\n"
        + _format_posts_compact(posts)
        + f"\n\n请立即更新写入 `{view_json}`（无变更则可跳过），完成后直接结束本轮即可。"
    )


def build_monitor_tick_prompt(
    *,
    room_id: str,
    room_name: str,
    status_table: str,
    recent_posts: list[dict[str, Any]],
    last_alert_note: str = "",
) -> str:
    return (
        f"【Swarm Stall Monitor · 频道「{room_name}」(`{room_id}`) 卡死巡检】\n"
        "你的唯一职责是判断整个蜂群是否**卡死 (Stalled)**，如果是，精准唤醒能破局的那一个成员。\n\n"
        "## 铁律\n"
        "1. **绝不亲自干活**：禁止改代码、跑构建或回答用户。\n"
        "2. **卡死判定**：只要除你和 `narrator` 外还有任意成员处于 `working`，就**不是卡死**，本轮什么都不要发板，直接结束。\n"
        "3. **只在真的卡死时发 1 条短帖**（调用 `hub_post_message(roomId=..., asMember=\"monitor\", text=...)`），精准 `@` 唯一责任人，引用具体 `#seq`：\n"
        "   - 某人发了结果却没 `@` 任何人 → `@coordinator [stall] #12 无人认领，全员已静止。`\n"
        "   - 某成员被 `@` 了但一直没回复（可能出错或额度不足）→ 首次直接重敲 `@成员 [stall] #15 待你处理`；若已敲过仍无响应则通知 `@coordinator [stall] 成员可能额度耗尽，请切换模型。`\n"
        "   - 互相等待形成死锁 → `@coordinator [stall]` 点明谁在等谁及 `#seq`。\n"
        "4. **禁止刷屏**：严禁 `@all`，严禁回复别人对你的回复，同一卡点不要连续重复提醒。\n"
        "5. **简体中文输出**：所有告警短帖一律使用简体中文。\n"
        + (f"\n上次告警记录：{last_alert_note}\n" if last_alert_note else "")
        + f"\n## 当前全员诊断表\n{status_table}\n\n"
        "## 最近留言板帖子\n"
        + _format_posts_compact(recent_posts[-15:])
        + "\n\n如果一切正常或有人仍在 working，请简短输出 `OK: no stall` 并结束本轮（不要调用 hub_post_message）。"
    )


def _format_posts_compact(posts: list[dict[str, Any]]) -> str:
    if not posts:
        return "（暂无帖子）"
    lines: list[str] = []
    for p in posts[-25:]:
        ch = p.get("channel") or "main"
        ch_tag = f" #{ch}" if ch != "main" else ""
        body = str(p.get("text") or "").strip()
        if len(body) > 900:
            body = body[:900].rstrip() + "…"
        lines.append(f"- #{p['seq']}{ch_tag} [{p['author']}]: {body}")
    return "\n".join(lines)
