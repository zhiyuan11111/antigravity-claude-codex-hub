<div align="center">

# Antigravity-Claude-Codex Hub (`多端协同台`)

**3-AI Command & Collaboration Center for Antigravity IDE — bridging Antigravity Commander, Claude Desktop, and OpenAI Codex in one multi-tab, split-screen MCP App.**

[![Version](https://img.shields.io/badge/version-2.2.0-4f8cff.svg)](https://github.com/zhiyuan11111/antigravity-claude-codex-hub/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-10b981.svg)](./LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows-0284c7.svg)](#prerequisites)

**English** | [简体中文](./README.zh-CN.md)

</div>

---

## Overview

**Antigravity-Claude-Codex Hub** (`多端协同台`) unifies three specialized AI coding agents inside a single native Antigravity side-pane workspace — eliminating manual copy-pasting, redundant polling loops, and quota waste:

- **Antigravity Commander** (`agy_bridge.py`) — Orchestrates tasks via a persistent `agy --input-format stream-json --output-format stream-json` process with session-scoped `--settings` overrides (never mutating your global Antigravity settings). Defaults to **Read-Only Commander** mode (hard-denying `write_file(*)` to avoid edit conflicts with Codex) with optional Full Access, plus automatic same-model recovery if a stale trajectory expires after a server restart.
- **Claude Desktop** (`claude_hub_mcp.py` + `claude_wakeup.py`) — Connects over zero-dependency stdio MCP + local SQLite WAL (`collab-hub`, zero network ports / zero CDP). Reads workspace files read-only, reports progress, submits structured Markdown plans, and wakes on demand via safe Windows UIA without background polling loops.
- **OpenAI Codex** (`server.py`) — Connects directly to `codex app-server --stdio` for live streaming of reasoning, terminal commands, file diffs, and interactive approval cards, with live approval/sandbox policy switching and strict config guards blocking `fast` / `priority` service tiers.

---

## Key Features

### 1. Swarm-Style Zero-Poll `@mention` Auto-Wakeup (`v2.2.0`)
- **Zero-Quota Sleep**: Antigravity dispatches tasks asynchronously (`wait=false`) and ends its turn immediately — sleeping at **0 token / 0 quota cost** even when Codex runs for 30+ minutes. Claude also sleeps on demand instead of running a polling loop.
- **Dual-Insurance Event Routing**:
  - **Auto-Callback to Dispatcher**: When Codex or Claude finishes a dispatched task, the host event router automatically wakes the dispatcher (`@Antigravity`) with a concise result summary.
  - **Explicit `@mention` Routing**: Writing `@ag` / `@antigravity` / `@claude` / `@codex` in any AI's final reply (ignoring code blocks and emails) immediately wakes the mentioned target — including turns initiated externally in **Codex Desktop**.
  - **Optional Auto-Review Toggle**: Enable *"Auto @AG review on Codex finish"* per room if you also want user-direct or Desktop Codex completions reviewed automatically.
- **Configurable Anti-Loop Brake**: Set per-room max consecutive auto-relay hops (`3 / 5 / 8 / 15 / 30 / Unlimited`), view compact centered routing pills (`⚡ Codex done → auto-woke @Antigravity · Hop 1/8`), and resume paused hops in one click or halt everything with **Interrupt**.

### 2. Multi-Conversation Tabs & Wide-Screen Split View (`v2.1.0`)
- **Top Tab Strip**: Each tab maps to an independent collaboration room with its own Antigravity / Claude / Codex sessions and working directory. Live status dots show **Running** (pulsing blue), **Pending Approval** (amber), and **Background Unread** (green). Double-click to rename; `×` hides a tab without deleting history.
- **Quick `+` Menu**: Create a blank 3-AI room, pull any existing local Codex thread into its own tab, or reopen hidden rooms.
- **2–3 Column Split Screen**: Cycle between 1 / 2 (`>720px`) / 3 (`>960px`) side-by-side columns with automatic narrow-pane collapse & restore. Click any pane to focus the shared bottom composer and telemetry bar on that conversation.

### 3. Real-Time Telemetry, Turn Stopwatch & Rich Previews
- **Accurate Per-Turn Metrics** (`token_telemetry.py`): Tracks per-turn tokens, 2.5s burst streaming `tok/s` (never diluted by long shell commands), context window usage, today/monthly per-model breakdown, and Codex rate-limit quota.
- **Live & Historical Turn Runtime**: Per-turn elapsed timers tick every second in-place across message badges, top tabs, split-pane headers, and top status pills, freezing to exact final duration on completion — and automatically inheriting real start timestamps from `thread_history_1.sqlite` for externally started Codex Desktop turns.
- **Rich Inline Media & Docs**: Displays per-sender model + reasoning effort pills, inline expandable local image previews with full-screen Lightbox, GFM tables, and a built-in local Markdown/code/directory viewer.

---

## Architecture

```mermaid
flowchart LR
    UI["Hub UI<br/>(monitor.html MCP App)"] <--> MCP["server.py<br/>MCP Server + @mention Router"]
    MCP <--> SQLite[("hub.sqlite3<br/>Rooms / Messages / Tasks / Wake Queue")]
    MCP <--> AG["agy_bridge.py<br/>Antigravity CLI (stream-json)"]
    MCP <--> Codex["codex app-server --stdio<br/>+ thread_history_1.sqlite"]
    Claude["Claude Desktop"] <--> CHM["claude_hub_mcp.py<br/>(collab-hub stdio MCP)"]
    CHM <--> SQLite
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
