<div align="center">

# 多端协同台 · Antigravity + Claude + Codex Hub

**五端 AI 协同、异构蜂群、时光机快照与独立桌面软件：同时支持 Antigravity IDE 侧边栏 MCP App 与独立原生桌面/网页/局域网软件形态，彻底打通 Antigravity、Claude、OpenAI Codex、OpenAI Dot 与 Gemini 网页端。**

[![版本](https://img.shields.io/badge/版本-v4.1.0-4f8cff.svg)](https://github.com/zhiyuan11111/antigravity-claude-codex-hub/releases)
[![开源协议: MIT](https://img.shields.io/badge/协议-MIT-10b981.svg)](./LICENSE)
[![支持平台](https://img.shields.io/badge/平台-Windows-0284c7.svg)](#环境要求)

[English](./README.md) | **简体中文**

</div>

---

## 项目简介

在复杂工程开发中，不同 AI 各有所长——Antigravity 负责总控拆解与验收、Claude 擅长深度架构规划与审查、Codex 专注落地编码与验证、Dot 适合云端异步长任务、Gemini 网页端提供超长深度思考与多视角参谋。来回切换窗口复制粘贴、或让 AI 空转轮询，既低效又白烧额度。

**多端协同台（Antigravity-Claude-Codex Hub）** 将五大 AI 能力与异构蜂群整合进同一个工作台：

| 协同成员 | 核心模块 | 核心能力 |
|---|---|---|
| **Antigravity 总指挥** | `ide_bridge.py` / `agy_bridge.py` | 按频道双引擎切换：**联动 IDE 主对话（`ide_chat`）**双向同步干净对话流并支持防串台 `app.sendMessage` 唤醒；或切换**内置 `agy` CLI（`agy_cli`）**实现多标签无人值守并发。 |
| **Claude 双引擎** | `claude_hub_mcp.py` / `claude_cli_bridge.py` / `claude_cli_guard.py` | 支持 **Claude Desktop**（`collab-hub` stdio MCP）与 **Claude Code CLI**（后台静默流式执行 + Fail-Closed 本地安全网关 + 可选 Windows WFP 内核出站隔离），支持只读规划 / 全权限执行与完整 28K/20K 频道上下文注入。 |
| **OpenAI Codex** | `server.py` / `codex_cli_bridge.py` | 直连 `codex app-server --stdio` 与 CLI 模式，实时流式展示思考过程、终端命令、文件 Diff 与交互审批卡，支持热切换审批/沙箱策略，启动前强制拦截禁用 `fast` / `priority` 高耗档位。 |
| **OpenAI Dot（云端）** | `dot_bridge.py` | 通过 MCP Events（`dots-bridge`）接入云端异步代理，支持任务进度时间线持久化、重启自动回填、中途提问自动提泡并唤醒总指挥、双向 `@dot` / `@ag` 路由与工作区活动雷达。 |
| **Gemini 网页端** | `gemini_web_bridge.py` | 基于独立浏览器配置目录的隔离 CDP 桥接（`:9225`），支持后台静默无窗口运行、实时模型与思考等级切换、按频道隔离对话与上下文注入、**3 档本地工作区文件读写与 CDP 自动传图看图（纯聊天 / 只读 / 读写）**以及最长 15 分钟深度思考流式播报。 |

---

## 核心特性

### 1. 独立桌面软件形态 + 系统托盘 + 五端 CLI 一键登录中心（`v4.0` – `v4.1`）
- **插件 / 独立软件双形态 + 原生托盘（`hub_http_server.py` + `standalone_app.py` + `win_tray.py`）**：既可作为 Antigravity 侧边栏插件运行，也可双击桌面「多端协同台」快捷方式以**无边框独立桌面软件**启动，并常驻原生 **Windows 系统托盘图标**（左键唤出窗口、右键打开浏览器/复制手机链接/完全退出后台）。
- **纯标准库 RFC 6455 WebSocket 实时推流（`/ws`）**：监听 `127.0.0.1:8768`（令牌鉴权，支持 `-Lan` 开启手机/平板局域网远程访问），实时推送对话、蜂群与流式增量更新，告别轮询卡顿。
- **五端账号与 CLI 一键登录中心（`cli_auth_service.py`）**：在「**设置 → 本地引擎**」顶部一站式体检 `agy` / `claude` / `codex` / `Gemini 网页端` / `Dot` 的安装版本与脱敏登录态，并提供一键登录入口（Claude 自动走 Fail-Closed 隔离 OAuth 代理网关，Codex 走官方 `codex login` 且严禁 fast 档位）。

### 2. 每轮隐形 Git 快照、右侧行级 Diff 审查与单标签独立 Worktree（`v4.0.0`）
- **时光机一键回滚（`git_checkpoint_service.py`）**：每轮发消息前自动通过临时 `GIT_INDEX_FILE` 将工作区存档到隐藏引用 `refs/hub-checkpoints/...`（**完全不污染你的 `git status` 与 `git log`**）。气泡与右侧栏均支持一键回退：**仅退对话（保留文件）** 或 **对话 + 工作区文件全部还原**（还原前自动打安全兜底快照，支持撤销回滚）。
- **右侧「变更」行级 Diff 审查与一键提交（`ui-src/git-panel.ts`）**：不用切回 IDE 即可在右侧栏直接查看红绿增删 Diff、一键提交全部变更。
- **普通对话标签页一键开独立 Worktree**：顶部 `+` 菜单新增 **「🌿 新建独立 Worktree 频道」**，让多个普通对话标签并行改同一仓库也互不踩踏，并在右侧栏可视化一键合入主分支或安全清理。

### 3. 异构多端蜂群框架（Swarm `v3.0` – `v4.0`）
- **跨厂商混编蜂群**（`swarm_engine.py`、`hub_swarm_mcp.py`）：在同一个共享留言板上混编调度 **Antigravity / Claude / Codex** Worker，各自独立锁定模型与职责，采用零轮询 `@mention` 事件驱动协作。
- **Git Worktree 并发隔离**（`swarm_worktree.py`）：并发改代码的 Worker 使用 `workspace="share"` 自动获得独立 `git worktree`，互不踩踏，验收后通过 `hub_swarm(action="merge")` 干净合回主分支。
- **4 标签蜂群控制台 & 六边形蜂巢图**（`ui-src/swarm-graph.ts`）：提供 **总览 / 留言板 / 成员 / 拓扑图** 视图，实时渲染六边形蜂巢集群与通信拓扑，支持宽屏右侧栏展开与窄屏竖向自适应。
- **默认蜂群蓝图与一键开会派群**：支持全局与单频道自定义默认蜂群蓝图（「先开短会再派人」或「直接拆分开工」），配合 `/hub`、`/codex`、`/claude` 快捷指令快速启动。

### 2. 云端代理接入与统一远程 Hub MCP（`v3.8` – `v3.10`）
- **OpenAI Dot 深度集成（`dot_bridge.py`）**：
  - 异步派发云端施工任务，任务进行中时间线落盘持久化，重启插件不丢进度。
  - 中途遇到阻塞问题或 `@mention` 自动提泡到主聊天流并唤醒总指挥；支持一键检查进度与快速交接。
- **Gemini 网页端直连（`gemini_web_bridge.py`）**：
  - **独立 CDP + 后台静默模式**：独立用户数据目录保留登录态，可一键切换无窗口后台运行不占任务栏。
  - **实时模型与思考等级选择器**：直接拉取并同步切换 Gemini 网页端模型与思考强度。
  - **按频道隔离上下文**：每个协同频道自动绑定独立的 Gemini 对话链接，并自动按需注入全量/增量频道消息，让网页版始终拥有完整上下文。
  - **本地工作区读写与 CDP 看图（`v3.11.0`）**：内置 **纯聊天 / 只读 / 读写** 三档权限开关，支持 Gemini 网页端在当前频道工作目录内安全列目录、搜索、读取、局部修改与写入文件（严禁路径逃逸与修改 `.git/`），并自动通过 CDP 上传本机截图让 Gemini 亲眼看图。
  - **深度思考抗中断**：支持最长 15 分钟深度思考实时展示思考阶段，自动关闭「休息一下」提示弹窗并内置卡死检测恢复。
- **统一远程 Hub MCP（`remote_hub_mcp.py`）**：
  - 支持将本地多端协同台（及可选 `deskuse` 桌面操控代理）通过 HTTPS 接入手机/网页端远程 MCP 客户端。
  - 内置 **OAuth 2.1 动态客户端注册（DCR）+ 6 位配对码**、**4 档实时权限分级**（`collab_only` → `read_only` → `workspace_write` → `full_control`）、严格审批拦截与一键 **紧急停止（Emergency Stop）** 总闸。

### 3. 零轮询 `@mention` 自动唤醒与防串角色保护（`v2.2` – `v3.9`）
- **空闲 AI 零额度休眠**：总指挥异步派单（`wait=false`）后立即结束本轮休眠——即便执行端连续跑 30 分钟以上，空闲 AI 也保持 **0 Token / 0 额度空耗**。
- **五端双向 `@mention` 路由**：在任意消息或 AI 回复中使用 `@ag` / `@claude` / `@codex` / `@dot` / `@gemini`（自动忽略代码块与邮箱）即可自动唤醒对应成员；支持按频道配置防循环接力上限（`3 / 5 / 8 / 15 / 30 / 无上限`）以及服务端硬性防串角色校验。
- **Claude Code CLI 双层 Fail-Closed 网络隔离**：`claude_cli_guard.py` 启动前强制校验本地安全网关状态与 `hold.block`，配合可选独立 x64 Windows WFP 内核级 AppId 出站锁（`claude_cli_wfp_lock.ps1`）与隔离 OAuth 登录脚本（`claude_cli_login.ps1`）。

### 4. 现代桌面双栏设置与丝滑交互体验（`v3.4` – `v3.10`）
- **现代桌面自适应双栏设置（`v3.10.0`）**：将全部配置梳理为 **常规与频道 / 本地引擎 / 云端与远程 / 协作与蜂群 / 模型与外观** 5 大清爽标签页，采用滑动开关与折叠式「高级连接配置」，并内置界面热重载与受保护插件服务重启。
- **多对话标签页 + 1～3 栏宽屏分屏**：每个标签页绑定独立房间与工作目录，实时显示运行/待审批/未读状态点；支持底部路由快捷切换弹层、右侧停靠栏单击展开/双击收起，以及 1～3 栏分屏自动折叠恢复。
- **流畅渲染引擎（`v3.9.9` – `v3.9.15`）**：Keyed 增量 DOM 协调更新、15 秒非阻塞 SWR 状态/用量轮询、0ms 乐观发送气泡、多模态图片粘贴/拖拽/上传与 Lightbox 预览，以及双 16:9 定制水彩画室壁纸与零黑屏启动画面。

### 5. 全方位实时用量、三端余量与本轮秒表（`token_telemetry.py`）
- **含蜂群子代理的精准统计**：汇总统计 Antigravity、Claude、Codex 及蜂群子代理的本轮 / 今日 / 本月分模型 Token 用量、2.5s 突发流式生成速度（`tok/s`）与上下文窗口占用环。
- **三端实时余量看板**：同步展示 **AG / CL / CX** 剩余额度、5h/7d 重置倒计时与双轨可视化进度卡。
- **原地跳动实时秒表**：消息头、标签页、分屏栏头每秒原地计时（无整页重绘），结束后定格为真实总耗时。

---

## 系统架构

```mermaid
flowchart LR
    UI["多端协同台 UI<br/>(monitor.html MCP App)"] <--> MCP["server.py<br/>MCP Server + @mention 事件路由"]
    MCP <--> SQLite[("hub.sqlite3<br/>频道 / 消息 / 任务 / 蜂群状态")]
    MCP <--> IDE["ide_bridge.py / agy_bridge.py<br/>Antigravity IDE 双向同步 & CLI"]
    MCP <--> Codex["codex app-server / CLI<br/>+ thread_history_1.sqlite"]
    MCP <--> Claude["claude_hub_mcp.py / claude_cli_bridge.py<br/>Claude Desktop & 隔离后台 CLI"]
    MCP <--> Dot["dot_bridge.py<br/>OpenAI Dot 云端 (MCP Events)"]
    MCP <--> Gemini["gemini_web_bridge.py<br/>Gemini 网页端 (独立 CDP :9225)"]
    MCP <--> Swarm["swarm_engine.py + swarm_worktree.py<br/>异构蜂群 & Git Worktree"]
    Remote["远程 MCP 客户端<br/>(手机 / 网页)"] <--> RMCP["remote_hub_mcp.py<br/>OAuth 2.1 + 4 档权限"]
    RMCP <--> SQLite
```

---

## 环境要求

- **操作系统**：Windows 10 / 11
- **Antigravity IDE**（已安装 `agy` CLI）
- **Python 3.11+**（可选安装 `Pillow` 以启用本地图片压缩内联预览）
- **OpenAI Codex CLI**（`codex` 已加入 PATH，支持 `codex app-server`）
- **Claude Desktop** 与/或 **Claude Code CLI**（可选）
- **Chrome 或 Edge**（可选，用于 Gemini 网页端独立 CDP 桥接）
- **Node.js 18+**（仅需修改 `ui-src/` 前端源码并重新打包 `monitor.html` 时安装，仓库已内置预构建产物）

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

### 3. 启用与配置

1. 在 Antigravity 的 **Customizations / Plugins** 页面启用 **多端协同台（`codex-app-bridge`）**；
2. 如已注册 Claude Desktop，重启一次 Claude Desktop 使 `collab-hub` 生效；
3. 在 Antigravity 对话中输入「**打开多端协同台**」即可启动；
4. （可选）在右上角「**设置 → 云端与远程**」中按需配置 **OpenAI Dot**、**Gemini 网页端** 与 **统一远程 Hub MCP**。

---

## 常用交互技巧

- **临时点名**：在输入框开头输入 `@ag`、`@claude`、`@codex`、`@dot` 或 `@gemini`，单次覆盖当前默认发送对象。
- **快捷指令**：在主对话中使用 `/hub`、`/codex`、`/claude` 快速调度三端协作或拉起默认蜂群。
- **多任务并行**：点击顶部 `+` 新建空白频道、拉入已有 Codex 会话或本地 Antigravity IDE 对话；宽屏下支持 2～3 栏分屏并排监控。

---

### 独立桌面软件一键启动（`v4.0.0`）

运行以下脚本即可在 Windows 桌面与开始菜单生成 **「多端协同台」** 独立软件快捷方式，双击即可无黑框启动独立窗口（不依赖打开 Antigravity IDE）：

```powershell
cd "$env:USERPROFILE\.gemini\config\plugins\codex-app-bridge"
powershell -ExecutionPolicy Bypass -File .\create_desktop_shortcut.ps1 -StartMenu
powershell -ExecutionPolicy Bypass -File .\launch_hub.ps1
```

> 给 `launch_hub.ps1` 附加 `-Lan` 参数即可开启局域网模式，使用令牌在手机或平板浏览器中同步盯进度与拍板。

---

## 前端二次开发与构建

前端源码位于 `ui-src/`（`template.html`、`styles.css`、`app.ts`、`swarm-graph.ts`、`build.mjs`），使用 `esbuild` 打包为单文件 MCP App `monitor.html`：

```powershell
cd ui-src
npm install
node build.mjs
```

---

## 安全与隐私说明

- **零个人敏感信息入库**：仓库不包含任何本地数据库（`hub.sqlite3`、`*.db`）、个人绝对路径（`mcp_config.json`）、域名、IP、SSH 密钥或 OAuth 令牌；本机运行期与云端配置仅保存在仓库外的 `~/.gemini/antigravity/plugin_data/codex-app-bridge/` 与 `~/.dots-bridge/`（亦可通过环境变量 `DOT_SSH_TARGET`、`DOT_SSH_KEY`、`CODEX_HUB_REMOTE_PUBLIC_URL` 注入）。
- **Codex 档位护栏**：`server.py` 启动前自动校验 `~/.codex/config.toml`，拦截禁用高消耗的 `fast` / `priority` 服务档位。
- **无侵入 CLI 隔离**：`agy_bridge.py` 仅通过进程级 `--settings` 临时覆盖参数，绝不改写全局 `~/.gemini/antigravity-cli/settings.json`。
- **远程与 CLI 纵深防护**：远程 Hub MCP 默认开启 OAuth 2.1 + 4 档权限控制 + 紧急停止总闸；Claude Code CLI 内置 Fail-Closed 代理校验与可选 WFP 内核出站锁。

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
