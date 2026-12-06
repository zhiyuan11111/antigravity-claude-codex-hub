---
name: codex
description: >-
  一键通过「多端协同台」将当前需求、计划或修复任务异步派发给 Codex 执行实施。
  当用户输入 `/codex`、`/codex <任务>` 或要求「交给 Codex 做」「让 Codex 实现/修/跑测试」时激活。
---

# `/codex` — 一键异步派单给 Codex 实施

通过多端协同台把当前任务直接派给 Codex 执行端实施，Antigravity 专注把关与验收。

## 执行步骤

1. **定位绑定频道与核对 Codex 状态**
   - 调用 `director_get_team_state`（留空 `roomId` 自动匹配当前 IDE 对话绑定的频道）。
   - 核对返回的 `resolvedRoomId`（确认对应当前对话，绝不盲目派进不相关的频道）及 `health.codex` 在线状态。

2. **整理高信噪比实施任务书并异步派发**
   - 结合用户刚输入的内容及当前对话已确定的方案/文件路径/门禁口径，组装清晰、无歧义的 Codex 实施指令。
   - 调用 `director_dispatch_task`：
     - `roomId`: 匹配到的 `resolvedRoomId`
     - `target`: `"codex"`
     - `kind`: `"implement"`
     - `prompt`: 完整可执行的任务指令与验收要求
     - `wait`: `false`
   - 严守全局铁律：**绝不开启或要求开启 Fast / Priority 模式**。

3. **汇报并休眠等待自动唤醒**
   - 简明回报派往的频道名、`taskId` 与任务摘要，随后**立刻结束本轮休眠**，等待 Codex 完成后自动唤醒回执再做验收。
