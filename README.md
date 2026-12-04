# 多端协同台 · Antigravity + Claude + Codex Hub (`v2.2.0`)

**将 Antigravity 总指挥、Claude Desktop（规划）与 OpenAI Codex（实施验证）打通在同一个侧边栏 MCP App 工作台中的三端协同插件。**

An interactive Antigravity MCP App plugin bridging **Antigravity Commander** (`agy stream-json`), **Claude Desktop** (via local SQLite WAL `collab-hub` MCP), and **Codex** (`codex app-server --stdio`) in a single multi-tab, split-screen command center with Swarm-style zero-poll `@mention` wakeup.

---

## 核心特性 (Highlights)

### 1. 三端分工与内置 Antigravity 总指挥
- **Antigravity 总指挥**（`agy_bridge.py`）：内置持久化 `agy --input-format stream-json --output-format stream-json` 进程，通过会话级 `--settings` 隔离权限（不改写全局配置），支持**只读审阅 + 专职指挥**（底层硬禁止写文件，避免与 Codex 并发冲突）与**全权限模式**，支持**全自动总包**与**确认后派发**。
- **Claude Desktop 协同**（`claude_hub_mcp.py` + `claude_wakeup.py`）：纯本地 SQLite WAL + stdio MCP，零网络端口、零 CDP；支持只读查看工作区代码、汇报进展、提交 Markdown 方案并交接 Codex，支持安全 UIA 按需唤醒与模型/思考强度同步。
- **Codex 实时实施**（`server.py`）：直连 `codex app-server --stdio`，实时流式展示思考、终端命令、文件变更与审批卡片，支持热切审批策略与沙箱权限，内置配置守卫严禁开启 `fast` / `priority` 服务档位。

### 2. Swarm 风格零轮询 `@mention` 自动唤醒（v2.2.0）
- **空闲 AI 零额度休眠**：Antigravity 异步派单（`wait=false`）后立即结束本轮休眠，Claude 按需唤醒不跑轮询循环——哪怕 Codex 连续跑 30 分钟以上，其他 AI 也保持 **0 Token / 0 额度空耗**。
- **双保险自动唤醒**：
  - **派单自动回 @**：A 派给 B 的任务完成后，宿主自动 `@A` 推送结果摘要将其唤醒验收。
  - **回复显式 @ 路由**：任意 AI 最终回复中写 `@ag` / `@antigravity` / `@总指挥` / `@claude` / `@codex`（自动忽略代码块与邮箱），宿主立即唤醒目标 AI，连 **Codex 桌面端** 发起并跑完的轮次同样支持检测唤醒。
- **防循环熔断 + 可视化路由条**：支持自定义单轮最大自动接力跳数（`3 / 5 / 8 / 15 / 30 次 / 无上限`），对话流居中展示精简路由胶囊，超限时自动暂停并弹出「重置计数并继续唤醒」按钮；点「中断」立即清空待发队列。

### 3. 多对话标签页 + 宽屏 2～3 栏并排分屏（v2.1.0）
- **顶部标签栏**：每个标签页对应一个独立协同频道（各自绑定独立的 AG / Claude / Codex 会话与目录），支持蓝点脉冲（运行中）、琥珀点（待审批）、绿点（后台未读）、双击改名、`×` 仅收起不删历史。
- **`+` 快捷建页**：一键新建空白协同对话、把本地任意已有 Codex 会话拉成独立标签页、或重新打开已收起的频道。
- **宽屏分屏 & 窄屏自适应**：一键在单栏 / 2 栏（`>720px`）/ 3 栏（`>960px`）间切换，面板拉窄自动折叠回单栏、拉宽自动恢复；共用底部输入框与状态栏，点击任意分屏栏即刻切换输入焦点。

### 4. 全方位实时用量、速度、本轮耗时与富媒体预览
- **三端精准计量**（`token_telemetry.py`）：支持每轮 Token、2.5s 突发流式输出速度（不被长命令稀释）、上下文窗口占用、今日/本月分模型统计、Codex 剩余额度。
- **实时与历史本轮耗时**：运行中每秒原地跳动（不整页重绘），结束后定格为本轮总耗时；自动读取 `thread_history_1.sqlite` 接管 Codex 桌面端已在运行的真实起始时间，并同步展示在消息头徽章、顶部标签页、分屏栏头与顶栏胶囊。
- **富媒体内联体验**：消息头显示各 AI 对应的模型与思考强度标签；本地图片支持气泡内点击展开预览 + 全屏 Lightbox；本地 Markdown / 代码 / 目录链接内置文档阅读器与 IDE / 系统打开。

---

## 架构概览 (Architecture)

```mermaid
flowchart LR
    UI["多端协同台 UI<br/>(monitor.html MCP App)"] <--> MCP["server.py<br/>MCP Server + Event Router"]
    MCP <--> SQLite[("hub.sqlite3<br/>Rooms / Messages / Tasks / Wake Queue")]
    MCP <--> AG["agy_bridge.py<br/>Antigravity CLI (stream-json)"]
    MCP <--> Codex["codex app-server --stdio<br/>+ thread_history_1.sqlite"]
    Claude["Claude Desktop"] <--> CHM["claude_hub_mcp.py<br/>(collab-hub stdio MCP)"]
    CHM <--> SQLite
    MCP -. "按需 UIA 唤醒 (@claude)" .-> Claude
```

---

## 环境要求 (Prerequisites)

- **OS**: Windows 10 / 11（Claude 窗口唤醒与路径处理基于 Windows；核心 Python / Codex / AG 桥接代码无第三方重依赖）
- **Antigravity IDE**（已安装 `agy` CLI）
- **Python 3.11+**（可选安装 `Pillow` 以启用本地图片缩略压缩预览）
- **OpenAI Codex CLI**（`codex` 在 PATH 中，支持 `codex app-server`）
- **Claude Desktop**（可选，用于 Claude 规划与 `collab-hub` MCP 协同）
- **Node.js 18+**（仅修改前端 `ui-src/` 重新构建 `monitor.html` 时需要，仓库已附带预构建产物）

---

## 快速安装 (Quick Start)

1. 将本仓库克隆到 Antigravity 插件目录：

```powershell
git clone https://github.com/zhiyuan11111/antigravity-claude-codex-hub.git "$env:USERPROFILE\.gemini\config\plugins\codex-app-bridge"
```

2. 运行一键安装脚本（自动生成本机 `mcp_config.json`，并可选自动向 Claude Desktop 注册 `collab-hub`）：

```powershell
cd "$env:USERPROFILE\.gemini\config\plugins\codex-app-bridge"
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

> 如暂不需要连接 Claude Desktop，可附加 `-SkipClaudeConfig` 参数。

3. 在 Antigravity 的 **Customizations / Plugins** 中启用 **多端协同台（`codex-app-bridge`）**，在对话中说「打开多端协同台」即可呼出侧边栏面板。

---

## 前端二次开发与构建 (Development)

前端源码位于 `ui-src/`（`template.html`、`styles.css`、`app.ts`、`build.mjs`），使用 esbuild 打包成单文件 MCP App `monitor.html`：

```powershell
cd ui-src
npm install
node build.mjs
```

---

## 安全与隐私说明 (Safety & Privacy)

- 本仓库不包含任何本地数据库（`hub.sqlite3`）、本机路径配置（`mcp_config.json`）或 API 密钥；所有数据均保存在用户本机 `~/.gemini/antigravity/plugin_data/codex-app-bridge/` 目录。
- `server.py` 启动前自动校验 `~/.codex/config.toml`，拦截禁用高消耗的 `fast` / `priority` 服务档位。
- `agy_bridge.py` 仅使用临时 `--settings` 参数覆盖，绝不修改用户全局 `~/.gemini/antigravity-cli/settings.json`。

## License

[MIT](./LICENSE)
