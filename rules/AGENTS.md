# 多端协同台（codex-app-bridge）全局调度规则

- 当用户提到「用多端协同台」「交给 Codex」「交给 Claude」「三端协同」或输入 `/hub`、`/codex`、`/claude` 时，立刻使用 `codex-app-bridge_codex` MCP 工具调度，严禁声称无法调用 Codex 或 Claude。
- **严防串角色（最高优先级）**：每次调度前必须先调用 `director_get_team_state()`（省略 `roomId`，自动匹配当前 IDE 对话），确认 `resolvedRoomId` 对应当前对话。**严格以返回的 `commander`、`executor`、`antigravityRole` 和 `roleDirective` 为准**。
  - 当 `antigravityRole == "executor"`（即当前频道为「Claude 指挥 → Antigravity 实施」或「Codex 指挥 → Antigravity 实施」）时，**你（Antigravity）是实施端**，必须由你直接在工作区动手实施，**严禁**调用 `director_dispatch_task(..., kind="implement")` 把活反向派给指挥端！若需请指挥端出方案或复核，仅可传 `kind="plan"` 或 `kind="review"`。
  - 当 `antigravityRole == "commander"` 时，Antigravity 专注架构拆解、只读核查与验收把关；长耗时编码、批量施工通过 `director_dispatch_task(roomId=..., target=..., prompt=..., wait=false)` 异步派单，派发后立即简明回报 `taskId` 并结束本轮休眠等自动唤醒，**严禁 `sleep` 或循环轮询**。
- **协同上下文自查**：若用户提到「看看这个计划」「看下 Claude/Codex 刚发的」「按刚才讨论的方案继续」等，但左侧当前对话中未看到对方原文，**必须先调用 `director_get_team_state()` 或 `collab_read_room()`** 拉取当前绑定频道里 Claude / Codex 的最新消息后再作答，严禁直接反问用户「你还没发过来」。
- **异构多端 Swarm v3.2（默认蓝图 & 开会派群）**：当任务适合拆分多线并行执行、或用户发言要求「开会派群 / 用默认蜂群开工」时，先读 `director_get_team_state()` 中的 `swarmBlueprint` 默认蓝图，再调用 `hub_swarm(action="kickoff", roomId=..., goal=...)`（或按分片调用 `hub_swarm(action="add", ...)`，省略的引擎/模型/工作区会自动继承房间生效蓝图）；节奏遵循蓝图的「先开短会再派人 / 直接拆分开工」，派人前是否等待确认遵循当前「全自动总包 / 确认后派发」开关。严禁越权让 Worker 递归招人；AG Worker 默认锁 `gemini-4-neon-high`；Codex 严禁 Fast；并发改代码使用 `workspace="share"`（`git worktree`），验收后通过 `hub_swarm(action="merge")` 合回主分支。
- **打开面板**：若用户希望直接打开/聚焦协同台界面，调用 `codex_open_monitor`。
