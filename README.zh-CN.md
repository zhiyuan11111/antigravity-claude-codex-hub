<div align="center">

# 多端协同台 · Antigravity + Claude + Codex Hub

**面向 Antigravity IDE 的三端 AI 协同指挥台：在一个多标签、可分屏的原生 MCP App 侧边栏里，彻底打通 Antigravity 总指挥、Claude Desktop（规划）与 OpenAI Codex（实施与验证）。**

[![版本](https://img.shields.io/badge/版本-v2.4.0-4f8cff.svg)](https://github.com/zhiyuan11111/antigravity-claude-codex-hub/releases)
[![开源协议: MIT](https://img.shields.io/badge/协议-MIT-10b981.svg)](./LICENSE)
[![支持平台](https://img.shields.io/badge/平台-Windows-0284c7.svg)](#环境要求)

[English](./README.md) | **简体中文**

</div>

---

## 项目简介

在复杂工程开发中，我们经常需要让不同 AI 各司其职——总指挥拆解与验收、Claude 深度规划架构、Codex 专注落地编码与跑测试，但来回切窗口复制粘贴、或者让一个 AI 傻等轮询既低效又白烧额度。

**多端协同台（Antigravity-Claude-Codex Hub）** 将三端能力整合到同一个侧边栏工作台内：

- **Antigravity 总指挥（`ide_bridge.py` + `agy_bridge.py`）**：每个协同频道均支持**双引擎自由切换**：
  - **联动 IDE 主对话（`ide_chat`，默认）**：直接实时同步左侧 Antigravity IDE 本地对话（`brain/<id>/transcript.jsonl` + `ConversationService`），只提取干净的用户发言与 Antigravity 回复/模型/Token，并通过官方 `app.sendMessage(...)` 将 `@ag` 与自动唤醒直投左侧主对话，彻底共享完整上下文，同时对后台标签实施**严格防串台保护**。
  - **内置 agy CLI（`agy_cli`）**：内置持久化后台 `agy --input-format stream-json --output-format stream-json` 独立子进程（会话级 `--settings` 覆盖，默认只读指挥不改全局配置），适合多标签完全后台无人值守并发。
- **Claude 双引擎执行与规划（`claude_hub_mcp.py` + `claude_cli_bridge.py` + `claude_cli_guard.py`）**：单频道支持在 **Claude Desktop (App)** 与 **Claude Code CLI (隔离后台)** 间自由切换，支持「仅只读规划」与「全权限执行（改代码 + 跑命令）」两档权限，并为原生 `claude.exe` 提供与桌面版一致的 **Fail-Closed 本地安全网关 + 独立 WFP 内核级网络隔离**。
- **OpenAI Codex 实时实施（`server.py`）**：直连 `codex app-server --stdio`，实时流式展示思考过程、终端命令、文件变更与交互审批卡片，支持不丢上下文热切换审批策略与沙箱权限，启动前强制校验 `~/.codex/config.toml` 拦截禁用 `fast` / `priority` 高耗模式。

---

## 核心特性

### 1. Antigravity 发任务 Claude 执行 + 双引擎 + Claude Code CLI 网络隔离（v2.4.0）
- **Antigravity 默认执行端切换（`agExecutor`）**：在「设置 → 角色分工与流程」中可按频道选择 **Codex 执行** / **Claude 执行** / **三端自由编排**（`ide_chat` 与 `agy_cli` 模式均可见）；选中 Claude 执行后，`director_dispatch_task` 默认直派 Claude，并在完成后自动回 `@Antigravity` 验收，零轮询闭环与 Codex 完全对齐。
- **Claude 双引擎（Desktop / CLI）+ 权限分档（只读 / 全权限）**：
  - **Claude Desktop (App)**：保留桌面版可视化界面、Artifacts 与本地安全联网隔离，并在切至「全权限执行」后放行 `claude_write_file` / `claude_edit_file` / `claude_run_command` 实施工具（无目录限制）。
  - **Claude Code CLI (隔离后台)**：静默运行原生 `claude.exe`（`stream-json --verbose`），支持工具步骤折叠、多轮 `--resume` 续聊、真实 Token 统计与随时「中断」。
- **Claude Code CLI 双层 Fail-Closed 网络隔离**：
  - **进程与代理层（`claude_cli_guard.py`）**：自动检测本地 `~/.claude-network-guard`，强制锁死代理到 `127.0.0.1:27894`、统一时区/语言并关闭非必要遥测与自动更新；启动前校验网关状态与 `hold.block`，异常时直接拒绝启动（Fail-Closed）。
  - **内核 WFP 层（`claude_cli_wfp_lock.ps1`）**：独立 Provider/SubLayer GUID（绝不改动桌面端已有规则），按 AppId 仅锁死 `claude.exe` 只能访问本地安全网关端口，阻断其他一切 IPv4/IPv6 直连。
  - **隔离登录脚本（`claude_cli_login.ps1`）**：以 `BROWSER=none` 在同一隔离环境下发起官方 OAuth 登录，方便复制到专用隐私浏览器完成订阅授权。

### 2. Antigravity IDE 本地对话双向同步 + 严格防串台唤醒（v2.3.0）
- **单频道双引擎切换**：新建频道默认采用「**联动 IDE 主对话**」，侧边栏与左侧 Antigravity IDE 对话实时共享同一份上下文，不再出现“插件里的 AG 和左侧对话各聊各的”；也可按频道单独切为「**内置 agy CLI**」独立后台跑多标签并发。
- **纯净对话流实时同步**：增量解析本地 IDE `transcript.jsonl` 中的干净用户发言与 Antigravity 最终回复（附真实模型名与 Token 消耗），过滤底层碎片噪声，单栏与 2～3 栏分屏均支持独立同步。
- **严格防串台自动唤醒**：仅当待唤醒事件匹配当前左侧活跃 IDE 对话时才通过 `app.sendMessage(...)` 自动注入；若为后台其他 IDE 对话标签，绝不误注入到当前窗口，而是点亮琥珀色提醒并弹出「**✓ 已切到左侧对应对话 · 立即发送唤醒**」一键确认卡片。
- **一键拉入 / 新建本地 IDE 对话**：顶部 `+` 菜单支持把任意本地 Antigravity IDE 对话一键拉成协同标签页，设置中也支持直接新建原生 IDE 对话。

### 2. Swarm 风格零轮询 `@mention` 自动唤醒（v2.2.0）
- **空闲 AI 零额度休眠**：Antigravity 默认采用异步派单（`wait=false`），派单后向用户简短说明即刻结束本轮休眠——哪怕 Codex 连续执行 30 分钟以上，总指挥与其他 AI 也保持 **0 Token / 0 额度空耗**；Claude 同样默认按需唤醒，无需运行轮询循环。
- **双保险自动唤醒路由**：
  - **派单自动回 @**：A 派给 B 的任务完成后，Python 宿主事件路由器（0 LLM 消耗）自动发 `@A` 推送结果摘要唤醒派单方验收。
  - **回复显式 @ 触发**：任意 AI 在最终回复中写 `@ag` / `@antigravity` / `@总指挥` / `@claude` / `@codex`（自动忽略代码块、行内反引号与邮箱，严禁自环与重复唤醒），宿主立即唤醒目标 AI——即便是 **Codex 桌面端** 发起并跑完的任务同样支持自动检测唤醒。
  - **可选自动验收开关**：可在每个频道单独开启「**Codex 完成后自动 @AG 验收**」，让用户直发或桌面端 Codex 完成后也能自动唤起总指挥把关。
- **防循环熔断 + 看板路由胶囊**：
  - 设置中支持自由配置单轮自动接力上限（`3 / 5 / 8（推荐）/ 15 / 30 次 / 无上限`），用户每发新消息自动清零计数。
  - 对话流居中展示精简路由提示条（如 `⚡ Codex 完成任务 → 已自动 @Antigravity 唤醒 · 第 1/8 跳`）；超限时自动暂停并弹出「**↻ 重置计数并继续唤醒**」卡片，点击「中断」立即清空待发队列。

### 3. 多对话标签页 + 宽屏 2～3 栏并排分屏（v2.1.0）
- **顶部多对话标签栏**：每个标签页对应一个独立的协同频道（各自独立绑定 Antigravity / Claude / Codex 会话与工作目录），内置本地缓存实现零闪烁瞬切。
  - **实时状态点**：蓝点脉冲（运行中）> 琥珀点（待确认审批）> 绿点（后台收到未读消息）> 灰点（空闲）。
  - **便捷操作**：双击标签名原地改名；点击 `×` 仅收起标签页（完整保留历史记录，随时可重新打开，彻底删除放在「设置」里防误删）。
- **`+` 快捷建页菜单**：一键新建空白协同对话、把本地任意已有 Codex 会话一键拉成独立标签页、或重新打开已收起的频道。
- **宽屏一键分屏 & 窄屏自适应**：支持单栏 / 2 栏（`>720px`）/ 3 栏（`>960px`）循环切换，拉窄至 `≤720px` 时自动折叠回单栏、拉宽自动恢复。共用底部输入框与状态栏，点击任意分屏栏即刻切换输入焦点并在底部路由芯片显示当前目标 `[频道名]`。

### 4. 全方位实时用量、速度、本轮耗时与富媒体体验
- **精准三端计量（`token_telemetry.py`）**：展示每轮 Token 用量、2.5s 突发流式生成速度（不被中间长命令稀释）、上下文窗口占用环、今日/本月分模型详细统计、Codex 剩余限额。
- **全位置实时秒表 + 历史总耗时**：
  - **消息头统计徽章**：合并展示用量、速度与本轮耗时（如 `6.9M tok · 25.2 tok/s · 27m 47s`），运行中每秒原地跳动（无整页重绘），结束后定格为本轮总耗时。
  - **标签页 / 分屏栏头 / 顶栏同步计时**：后台运行的对话标签也能直接看到已跑多久，且自动从 `thread_history_1.sqlite` 接管 Codex 桌面端已在运行的真实起始时间。
- **富媒体阅读体验**：消息头显示各 AI 对应的模型与思考强度胶囊；本地图片链接支持气泡内点击展开缩略预览 + 全屏 Lightbox；支持 GFM 表格与内置本地 Markdown / 代码 / 目录阅读器。

---

## 系统架构

```mermaid
flowchart LR
    UI["多端协同台 UI<br/>(monitor.html MCP App)"] <--> MCP["server.py<br/>MCP Server + @mention 事件路由"]
    MCP <--> SQLite[("hub.sqlite3<br/>频道 / 消息 / 任务 / 唤醒队列")]
    MCP <--> IDE["ide_bridge.py<br/>本地 IDE 对话同步 + app.sendMessage"]
    MCP <--> AG["agy_bridge.py<br/>Antigravity CLI (stream-json)"]
    MCP <--> Codex["codex app-server --stdio<br/>+ thread_history_1.sqlite"]
    Claude["Claude Desktop"] <--> CHM["claude_hub_mcp.py<br/>(collab-hub stdio MCP)"]
    CHM <--> SQLite
    MCP <--> CCLI["claude_cli_bridge.py<br/>Claude Code CLI (隔离后台)"]
    MCP -. "按需 UIA 唤醒 (@claude)" .-> Claude
```

---

## 环境要求

- **操作系统**：Windows 10 / 11
- **Antigravity IDE**（已安装 `agy` CLI）
- **Python 3.11+**（可选安装 `Pillow` 以启用本地图片压缩内联预览）
- **OpenAI Codex CLI**（`codex` 已加入 PATH，支持 `codex app-server`）
- **Claude Desktop**（可选，用于 Claude 深度规划与 `collab-hub` 协同）
- **Node.js 18+**（仅需修改前端源码 `ui-src/` 并重新打包 `monitor.html` 时安装，仓库已内置预构建产物）

---

## 快速安装

### 1. 克隆到 Antigravity 插件目录

```powershell
git clone https://github.com/zhiyuan11111/antigravity-claude-codex-hub.git "$env:USERPROFILE\.gemini\config\plugins\codex-app-bridge"
```

### 2. 运行一键安装脚本

自动生成本机 `mcp_config.json`，并可选无损向 Claude Desktop 的 `claude_desktop_config.json` 注册 `collab-hub`：

```powershell
cd "$env:USERPROFILE\.gemini\config\plugins\codex-app-bridge"
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

> 如暂不需要连接 Claude Desktop，可附加 `-SkipClaudeConfig` 参数。

### 3. 启用并使用

1. 在 Antigravity 的 **Customizations / Plugins** 页面启用 **多端协同台（`codex-app-bridge`）**；
2. 如已注册 Claude Desktop，重启一次 Claude Desktop 使 `collab-hub` 生效；
3. 在 Antigravity 对话中直接输入「**打开多端协同台**」，即可在侧边栏打开三端协同工作台！

---

## 常用交互技巧

- **临时点名**：在输入框开头输入 `@ag`、`@claude` 或 `@codex`，单次覆盖当前默认发送对象。
- **多任务并行**：点击顶部标签栏 `+` 按钮新建空白频道或直接拉取本地已有 Codex 会话；在宽屏下点击右侧 `分屏` 按钮同时盯住 2～3 个对话。
- **防循环保护**：在右上角「设置 → 角色分工与流程」中可随时调整 **AI 互相 @ 自动接力上限**（含「无上限」）以及 **Codex 完成后自动 @AG 验收** 开关。

---

## 前端二次开发与构建

前端源码位于 `ui-src/`（`template.html`、`styles.css`、`app.ts`、`build.mjs`），使用 `esbuild` 打包为单文件 MCP App `monitor.html`：

```powershell
cd ui-src
npm install
node build.mjs
```

---

## 安全与隐私说明

- 仓库内不包含任何本地数据库（`hub.sqlite3`）、个人绝对路径配置（`mcp_config.json`）或密钥；所有运行期数据均仅保存在本机 `~/.gemini/antigravity/plugin_data/codex-app-bridge/`。
- `server.py` 启动前自动校验 `~/.codex/config.toml`，拦截禁用高消耗的 `fast` / `priority` 服务档位。
- `agy_bridge.py` 仅通过进程级 `--settings` 临时覆盖参数，绝不改写全局 `~/.gemini/antigravity-cli/settings.json`。

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
