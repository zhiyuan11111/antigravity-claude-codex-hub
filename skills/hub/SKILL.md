---
name: hub
description: >-
  一键启动「多端协同台」总指挥模式（Antigravity 统筹拆单 + 自动调度 Codex / Claude 执行与验收）。
  当用户输入 `/hub`、说「用多端协同台」「交给协同台推进」，或需要把当前对话的计划/需求通过多端协同台异步派给 Codex 或 Claude 执行时激活。
---

# `/hub` — 多端协同台总指挥一键调度

进入「多端协同台」总指挥模式：你（Antigravity）负责需求对齐、只读核查、拆单派发与验收把关，把具体编码实施、批量改动、渲染验证或深度方案交给绑定频道的 Codex / Claude 执行端。

## 执行步骤

1. **自动定位当前对话绑定的频道与真实角色（严防串角色）**
   - 调用 `director_get_team_state`（省略 `roomId` 以自动匹配当前前台 IDE 对话；若已知当前对话 ID 可传入 `ideConversationId`）。
   - **第一时间核对返回的 `commander`、`executor`、`antigravityRole` 和 `roleDirective`**：
     - **若 `antigravityRole == "executor"`**（例如 `Claude 指挥 → Antigravity 实施` 或 `Codex 指挥 → Antigravity 实施`）：**你就是实施端**！严禁调用 `director_dispatch_task(..., kind="implement")` 把施工反向派给指挥端。此时如果已有明确方案/用户修改意见，直接由你在工作区动手实施并自检；如果确实需要先请指挥端出方案或复核，仅允许传 `kind="plan"` 或 `kind="review"`。
     - **若 `antigravityRole == "commander"`**：继续下面第 2–4 步，由你统筹拆单派发。
   - 如果当前对话尚未绑定任何频道（`matchedIdeConvId` 为空且 `rooms` 中无同名/关联频道）：
     - 先看 `rooms` 里是否有与当前任务主题对应的频道（如 `枪械系统`、`ui 视觉`、`地图建设`），匹配明确则直接选用；
     - 否则简短提示用户在右侧协同台点「+ 新建频道」并绑定当前 IDE 对话（或询问用户希望派往哪个已有频道）。

2. **判断目标执行端与任务类型**
   - 遵循当前频道的 `viewMode` 与 `defaultExecutor`（`codex` 或 `claude`）；如在多端模式下可按任务性质分工：
     - **Codex（`target="codex"`）**：编码实现、批量重构、3D/渲染脚本、自动化测试、门禁自检与 Git 提交。
     - **Claude（`target="claude"`）**：架构评审、UI/美术视觉设计方案、文档撰写或按频道权限（`readonly_plan` / `full_access`）执行。
   - **禁止开启 Codex Fast 模式**（严格遵守全局规则，绝不要求 Codex 使用 fast/priority 模式）。
   - 若派给 Claude CLI，注意节省 Pro 5h 额度：多图目检优先拼 `contact_sheet` 读 1 张图，而非单轮读几十张高清原图。

3. **精准异步派单（`wait=false`）**
   - 把当前需求或已确认方案整理成**自包含、可验证的任务书**（目标、精确文件路径、约束红线、明确验收标准），调用：
     `director_dispatch_task(roomId=<resolvedRoomId>, target=<codex|claude>, prompt=<任务书>, wait=false)`
   - 若用户同时希望查看协同台界面，可调用 `codex_open_monitor(roomId=<resolvedRoomId>)`。

4. **零轮询立刻休眠**
   - 派单成功后，向用户简明汇报：**频道名、`taskId`、目标执行端、核心交付物与验收口径**。
   - **立即结束本轮休眠**，等待执行端完成后由协同台自动唤醒你验收；**绝不**用命令或循环轮询等待结果。
