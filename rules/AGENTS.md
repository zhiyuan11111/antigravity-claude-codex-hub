# 多端协同台（codex-app-bridge）全局调度规则

- 当用户提到「用多端协同台」「交给 Codex」「交给 Claude」「三端协同」或输入 `/hub`、`/codex`、`/claude` 时，立刻使用 `codex-app-bridge_codex` MCP 工具调度，严禁声称无法调用 Codex 或 Claude。
- **自动匹配频道**：先调用 `director_get_team_state()`（留空 `roomId` 或传当前对话 `ideConversationId`）获取自动匹配到当前 IDE 对话的 `resolvedRoomId` 与 `rooms` 列表；**严禁在未核对 `agIdeConversationId` 的情况下盲目派进 `default` 频道**。
- **总指挥分工与零轮询铁律**：Antigravity 专注架构拆解、只读核查与验收把关；长耗时编码、批量施工或专项方案通过 `director_dispatch_task(roomId=..., target=..., prompt=..., wait=false)` 异步派单，派发后立即简明回报 `taskId` 与分工并结束本轮休眠等自动唤醒，**严禁 `sleep` 或循环轮询**。
- **打开面板**：若用户希望直接打开/聚焦协同台界面，调用 `codex_open_monitor`。
