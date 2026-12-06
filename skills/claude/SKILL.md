---
name: claude
description: >-
  一键通过「多端协同台」将当前需求、架构评审、UI/视觉设计或专项施工异步派发给 Claude（隔离 CLI / Desktop）。
  当用户输入 `/claude`、`/claude <任务>` 或要求「交给 Claude 看/规划/执行」时激活。
---

# `/claude` — 一键异步派单给 Claude 规划或执行

通过多端协同台把当前任务派给 Claude（自动沿用当前频道配置的隔离 Claude Code CLI 或 Claude Desktop 模式）。

## 执行步骤

1. **先核对绑定频道和真实角色（严防串角色）**
   - 每次派单前先调用 `director_get_team_state`（省略 `roomId`，自动匹配当前 IDE 对话）。确认 `resolvedRoomId` 对应当前对话，严格以返回的 `commander`、`executor`、`antigravityRole` 和 `roleDirective` 为准。
   - 若 `antigravityRole == "executor"`，由 Antigravity 在工作区实施并自检。严禁调用 `director_dispatch_task(..., kind="implement")` 反向派单。确需请当前指挥端协助时，仅使用 `kind="plan"` 或 `kind="review"`，目标以 `commander` 为准。
   - 若 `antigravityRole == "commander"`，核对 `health.claude` 与 `room.claudePermMode` 后继续异步派单。

2. **整理任务书并注意 Pro 额度友好**
   - 结合当前对话上下文，给出明确边界（是否只读、输出目录、验收标准）。
   - 若涉及多图视觉审查，优先要求把多张图拼成单张 `contact_sheet` 对照查看，避免单轮读取几十张大图导致上下文膨胀与 5h 额度快速耗尽。
   - 调用 `director_dispatch_task`：
     - `roomId`: 匹配到的 `resolvedRoomId`
     - `target`: `"claude"`
     - `kind`: 规划用 `"plan"`，复核用 `"review"`，只有 `room.claudePermMode == "full_access"` 时才能派发 `"implement"`。
     - `prompt`: 完整任务书
     - `wait`: `false`

3. **汇报并休眠等待自动唤醒**
   - 简明回报频道名、`taskId` 与执行模式（规划/实施），随后**立刻结束本轮休眠**，等待 Claude 完成后自动唤醒回执再验收。
