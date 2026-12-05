<div align="center">

# Antigravity-Claude-Codex Hub (`多端协同台`)

**3-AI Command & Collaboration Center for Antigravity IDE — bridging Antigravity Commander, Claude Desktop, and OpenAI Codex in one multi-tab, split-screen MCP App.**

[![Version](https://img.shields.io/badge/version-2.4.0-4f8cff.svg)](https://github.com/zhiyuan11111/antigravity-claude-codex-hub/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-10b981.svg)](./LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows-0284c7.svg)](#prerequisites)

**English** | [简体中文](./README.zh-CN.md)

</div>

---

## Overview

**Antigravity-Claude-Codex Hub** (`多端协同台`) unifies three specialized AI coding agents inside a single native Antigravity side-pane workspace — eliminating manual copy-pasting, redundant polling loops, and quota waste:

- **Antigravity Commander** (`ide_bridge.py` + `agy_bridge.py`) — Supports **two per-room engines**:
  - **IDE Main Chat Sync (`ide_chat`, default)**: Syncs clean dialogue turns (`USER_INPUT` + `PLANNER_RESPONSE` with model & token metrics) directly from local Antigravity IDE conversations (`brain/<id>/transcript.jsonl` + `ConversationService`), and delivers `@ag` / auto-wakeup prompts directly into the active IDE conversation via MCP App `app.sendMessage(...)` with **strict anti-cross-talk protection** for background tabs.
  - **Embedded `agy` CLI (`agy_cli`)**: Runs a persistent background `agy --input-format stream-json --output-format stream-json` process with session-scoped `--settings` overrides (defaults to Read-Only Commander mode, never mutating global settings) for fully unattended multi-tab concurrency.
- **Claude Dual Engine** (`claude_hub_mcp.py` + `claude_cli_bridge.py` + `claude_cli_guard.py`) — Supports both **Claude Desktop (App)** via zero-dependency stdio MCP (`collab-hub`, supporting both Read-Only Plan and Full-Access Execution tools `claude_write_file` / `claude_edit_file` / `claude_run_command`) and **Claude Code CLI (Isolated Background)** via streaming `claude -p --output-format stream-json --verbose` with **fail-closed local proxy + independent Windows WFP outbound isolation**.
- **OpenAI Codex** (`server.py`) — Connects directly to `codex app-server --stdio` for live streaming of reasoning, terminal commands, file diffs, and interactive approval cards, with live approval/sandbox policy switching and strict config guards blocking `fast` / `priority` service tiers.

---

## Key Features

### 1. Antigravity → Claude Execution Mode, Dual Claude Engine & Fail-Closed CLI Isolation (`v2.4.0`)
- **Configurable Antigravity Executor (`agExecutor`)**: Per-room selector in Settings (**Codex Execution** / **Claude Execution** / **Auto 3-AI Orchestration**) lets Antigravity dispatch implementation tasks directly to Claude (`director_dispatch_task`) and receive automatic `@Antigravity` completion wakeups — matching Codex's zero-poll closed loop.
- **Dual Claude Engine (`desktop` / `cli`) & Permission Modes (`readonly_plan` / `full_access`)**:
  - **Claude Desktop (App)**: Keeps your Claude Desktop visual UI, Artifacts, and local network guard intact while optionally unlocking full-access execution tools (`claude_write_file`, `claude_edit_file`, `claude_run_command`, gated per room).
  - **Claude Code CLI (Isolated Background)**: Runs native `claude.exe` silently in the background with live step streaming, `--resume` session continuity, real token ledger tracking, and instant **Interrupt** support.
- **Two-Layer Fail-Closed Network Isolation for Claude Code CLI**:
  - **App/Process Layer (`claude_cli_guard.py`)**: Detects local `~/.claude-network-guard`, pins `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` to the local guard gateway, normalizes `TZ`/`LANG`, disables telemetry/auto-updates, and refuses to launch if `hold.block` is active or the guard status is not permitted.
  - **Kernel WFP Layer (`claude_cli_wfp_lock.ps1`)**: Optional standalone x64 WFP AppId outbound lock (using its own distinct Provider/SubLayer GUIDs so it never modifies any existing Claude Desktop guard) blocking all non-gateway IPv4/IPv6 outbound traffic from `claude.exe`.
  - **Isolated OAuth Helper (`claude_cli_login.ps1`)**: Launches CLI login with `BROWSER=none` inside the same fail-closed proxy environment so you can paste the OAuth URL into your isolated browser.

### 2. Antigravity IDE Local Conversation 2-Way Sync & Anti-Cross-Talk Wakeup (`v2.3.0`)
- **Per-Room Dual Engine (`ide_chat` / `agy_cli`)**: Rooms default to **IDE Main Chat Sync** so the side-pane shares the exact same conversation history and context as your left-hand Antigravity IDE chat — while any tab can switch to **Embedded `agy` CLI** when you need background unattended multi-tab execution.
- **Clean Real-Time Transcript Sync**: Reads clean user messages and Antigravity replies (with live model tags and token counts) from local IDE `transcript.jsonl` without duplicating low-level tool noise, across both single-pane and 2–3 column split views.
- **Strict Anti-Cross-Talk Wakeup**: Auto-injects `@Antigravity` wakeups via official `app.sendMessage(...)` only when the wakeup matches the active IDE conversation; background IDE tabs show an amber indicator and a 1-click **"Switched to target IDE chat · Send Wakeup"** confirmation card so cross-tab messages never land in the wrong conversation.
- **1-Click IDE Tab Creation**: Pull any local Antigravity IDE conversation into its own tab from the top `+` menu, or create a fresh native IDE conversation directly from Settings.

### 2. Swarm-Style Zero-Poll `@mention` Auto-Wakeup (`v2.2.0`)
- **Zero-Quota Sleep**: Antigravity dispatches tasks asynchronously (`wait=false`) and ends its turn immediately — sleeping at **0 token / 0 quota cost** even when Codex runs for 30+ minutes. Claude also sleeps on demand instead of running a polling loop.
- **Dual-Insurance Event Routing**:
  - **Auto-Callback to Dispatcher**: When Codex or Claude finishes a dispatched task, the host event router automatically wakes the dispatcher (`@Antigravity`) with a concise result summary.
  - **Explicit `@mention` Routing**: Writing `@ag` / `@antigravity` / `@claude` / `@codex` in any AI's final reply (ignoring code blocks and emails) immediately wakes the mentioned target — including turns initiated externally in **Codex Desktop**.
  - **Optional Auto-Review Toggle**: Enable *"Auto @AG review on Codex finish"* per room if you also want user-direct or Desktop Codex completions reviewed automatically.
- **Configurable Anti-Loop Brake**: Set per-room max consecutive auto-relay hops (`3 / 5 / 8 / 15 / 30 / Unlimited`), view compact centered routing pills (`⚡ Codex done → auto-woke @Antigravity · Hop 1/8`), and resume paused hops in one click or halt everything with **Interrupt**.

### 3. Multi-Conversation Tabs & Wide-Screen Split View (`v2.1.0`)
- **Top Tab Strip**: Each tab maps to an independent collaboration room with its own Antigravity / Claude / Codex sessions and working directory. Live status dots show **Running** (pulsing blue), **Pending Approval** (amber), and **Background Unread** (green). Double-click to rename; `×` hides a tab without deleting history.
- **Quick `+` Menu**: Create a blank 3-AI room, pull any existing local Codex thread into its own tab, or reopen hidden rooms.
- **2–3 Column Split Screen**: Cycle between 1 / 2 (`>720px`) / 3 (`>960px`) side-by-side columns with automatic narrow-pane collapse & restore. Click any pane to focus the shared bottom composer and telemetry bar on that conversation.

### 4. Real-Time Telemetry, Turn Stopwatch & Rich Previews
- **Accurate Per-Turn Metrics** (`token_telemetry.py`): Tracks per-turn tokens, 2.5s burst streaming `tok/s` (never diluted by long shell commands), context window usage, today/monthly per-model breakdown, and Codex rate-limit quota.
- **Live & Historical Turn Runtime**: Per-turn elapsed timers tick every second in-place across message badges, top tabs, split-pane headers, and top status pills, freezing to exact final duration on completion — and automatically inheriting real start timestamps from `thread_history_1.sqlite` for externally started Codex Desktop turns.
- **Rich Inline Media & Docs**: Displays per-sender model + reasoning effort pills, inline expandable local image previews with full-screen Lightbox, GFM tables, and a built-in local Markdown/code/directory viewer.

---

## Architecture

```mermaid
flowchart LR
    UI["Hub UI<br/>(monitor.html MCP App)"] <--> MCP["server.py<br/>MCP Server + @mention Router"]
    MCP <--> SQLite[("hub.sqlite3<br/>Rooms / Messages / Tasks / Wake Queue")]
    MCP <--> IDE["ide_bridge.py<br/>Local IDE Conversations + app.sendMessage"]
    MCP <--> AG["agy_bridge.py<br/>Antigravity CLI (stream-json)"]
    MCP <--> Codex["codex app-server --stdio<br/>+ thread_history_1.sqlite"]
    Claude["Claude Desktop"] <--> CHM["claude_hub_mcp.py<br/>(collab-hub stdio MCP)"]
    CHM <--> SQLite
    MCP <--> CCLI["claude_cli_bridge.py<br/>Claude Code CLI (Fail-Closed Guard)"]
    MCP -. "On-demand UIA wake (@claude)" .-> Claude
```

---

## Prerequisites

- **OS**: Windows 10 / 11
- **Antigravity IDE** (with `agy` CLI installed)
- **Python 3.11+** (optional `Pillow` for compressed inline image previews)
- **OpenAI Codex CLI** (`codex` on `PATH` supporting `codex app-server`)
- **Claude Desktop** *(optional, for Claude planning via `collab-hub`)*
- **Node.js 18+** *(only required if rebuilding `monitor.html` from `ui-src/`)*

---

## Quick Start

1. Clone into your Antigravity plugins directory:

```powershell
git clone https://github.com/zhiyuan11111/antigravity-claude-codex-hub.git "$env:USERPROFILE\.gemini\config\plugins\codex-app-bridge"
```

2. Run the one-click installer (generates local `mcp_config.json` and optionally registers `collab-hub` in Claude Desktop):

```powershell
cd "$env:USERPROFILE\.gemini\config\plugins\codex-app-bridge"
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

> Pass `-SkipClaudeConfig` if you don't use Claude Desktop.

3. Enable **多端协同台 (`codex-app-bridge`)** in Antigravity **Customizations / Plugins**, then ask Antigravity to open the monitor (`codex_open_monitor` / "打开多端协同台").

---

## UI Development

Source files live in `ui-src/` (`template.html`, `styles.css`, `app.ts`, `build.mjs`) and compile into the self-contained single-file MCP App `monitor.html`:

```powershell
cd ui-src
npm install
node build.mjs
```

---

## Privacy & Safety

- No local SQLite databases (`hub.sqlite3`), personal paths (`mcp_config.json`), or credentials are ever committed. Runtime data stays strictly local under `~/.gemini/antigravity/plugin_data/codex-app-bridge/`.
- `server.py` validates `~/.codex/config.toml` before startup and blocks `fast` / `priority` service tiers.
- `agy_bridge.py` passes temporary `--settings` flags only and never modifies `~/.gemini/antigravity-cli/settings.json`.

## License

[MIT](./LICENSE)
