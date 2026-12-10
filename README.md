<div align="center">

# Antigravity-Claude-Codex Hub (`多端协同台`)

**5-AI Command, Heterogeneous Swarm, Git Checkpoints & Standalone Desktop/Web/Remote MCP Hub — unifying Antigravity, Claude, OpenAI Codex, OpenAI Dot, and Gemini Web as both an Antigravity MCP App and a standalone native desktop/web app.**

[![Version](https://img.shields.io/badge/version-4.1.0-4f8cff.svg)](https://github.com/zhiyuan11111/antigravity-claude-codex-hub/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-10b981.svg)](./LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows-0284c7.svg)](#prerequisites)

**English** | [简体中文](./README.zh-CN.md)

</div>

---

## Overview

**Antigravity-Claude-Codex Hub** (`多端协同台`) brings five AI agents into a single native Antigravity side-pane workspace — eliminating manual copy-pasting, blind polling loops, context fragmentation, and quota waste:

| Agent | Module(s) | Capabilities |
|---|---|---|
| **Antigravity** | `ide_bridge.py`, `agy_bridge.py` | Per-room dual engine: **IDE Main Chat 2-Way Sync (`ide_chat`)** with strict anti-cross-talk `app.sendMessage` wakeups, or **Embedded `agy` CLI (`agy_cli`)** for headless background concurrency. |
| **Claude** | `claude_hub_mcp.py`, `claude_cli_bridge.py`, `claude_cli_guard.py` | Dual engine: **Claude Desktop** (`collab-hub` stdio MCP) or **Claude Code CLI** (isolated background streaming with fail-closed local proxy + optional Windows WFP kernel outbound lock), Read-Only Plan vs. Full-Access Execution, and full 28K/20K room context packing. |
| **OpenAI Codex** | `server.py`, `codex_cli_bridge.py` | Direct `codex app-server --stdio` and CLI modes with live streaming reasoning, terminal commands, file diffs, interactive approval/sandbox switching, and strict `fast` / `priority` tier blocking. |
| **OpenAI Dot** | `dot_bridge.py` | Cloud async agent via MCP Events (`dots-bridge`) with persistent in-flight progress timelines, mid-task question/mention promotion, bidirectional `@dot` / `@ag` auto-wakeup, and workspace activity radar. |
| **Gemini Web** | `gemini_web_bridge.py` | Isolated Chrome/Edge CDP bridge (`:9225`) with silent headless background mode, live model & thinking-level selector, per-room conversation isolation + context injection, **3-tier local workspace read/write tools & CDP image upload (`chat_only` / `read_only` / `read_write`)**, and 15-minute deep-thinking streaming. |

---

## Key Features

### 1. Standalone Desktop / Web / LAN App + System Tray + CLI Login Center (`v4.0` – `v4.1`)
- **Dual-Mode Architecture (`hub_http_server.py` + `standalone_app.py` + `win_tray.py`)**: Run inside Antigravity IDE's side pane (MCP App) **or** as an independent frameless native desktop software (`launch_hub.vbs` / Desktop shortcut via `create_desktop_shortcut.ps1`) complete with a zero-dependency **Windows System Tray** icon (left-click to pop up window, right-click for browser/LAN URL copy or clean daemon exit).
- **Zero-Polling Real-Time WebSocket (`/ws`)**: Pure-stdlib RFC 6455 WebSocket push server (`127.0.0.1:8768`, token-protected, optional `--lan` mode for phone/tablet browsers) broadcasts live message, room, Swarm, and streaming deltas instantly.
- **Five-Engine Account & CLI Login Center (`cli_auth_service.py`)**: Unified health & auth dashboard in **Settings → Local Engines** showing installed versions and masked login states for `agy`, `claude` (with fail-closed isolated OAuth login), `codex` (`codex login`), Gemini Web, and OpenAI Dot with 1-click login launchers.

### 2. Per-Turn Hidden Git Checkpoints, Inline Diff Reviewer & Per-Tab Worktrees (`v4.0.0`)
- **Time-Machine Checkpoints (`git_checkpoint_service.py`)**: Automatically snapshots the working tree before each user turn into hidden Git refs (`refs/hub-checkpoints/...` via temporary `GIT_INDEX_FILE` — **zero pollution** to your `git status` or `git log`). Roll back any turn in one click: **Conversation-Only Rewind** or **Restore Files + Conversation** (always saving an automatic `pre-rollback` safety backup first).
- **Right-Dock Inline Diff & 1-Click Commit (`ui-src/git-panel.ts`)**: Inspect modified/untracked files with syntax-colored `+`/`-` unified diffs right inside the Hub's **Changes (`变更`)** right-dock tab, and commit with one click.
- **Per-Tab Isolated Git Worktrees**: Create isolated Git worktree branches directly from the `+` new-tab menu so multiple regular chat tabs can edit code concurrently without collisions, then merge or clean up visually in one click.

### 3. Heterogeneous Multi-Vendor Swarm (`v3.0` – `v4.0`)
- **Mix Vendors in One Swarm** (`swarm_engine.py`, `hub_swarm_mcp.py`): Orchestrate **Antigravity**, **Claude**, and **Codex** workers together on a shared message board with per-worker roles, model locks, and zero-poll `@mention` routing.
- **Git Worktree Concurrency (`swarm_worktree.py`)**: Code-editing workers spawned with `workspace="share"` each get an isolated `git worktree`, then merge cleanly back into the main branch after verification.
- **4-Tab Swarm Console & Hexagonal Hive Graph** (`ui-src/swarm-graph.ts`): Switch between **Overview**, **Board**, **Members**, and **Graph** (live hexagonal Hive cluster map + `@mention` topology) inside either the main pane or collapsible right dock.
- **Reusable Blueprint Presets**: Configure global or per-room default Swarm blueprints (including *meeting-then-spawn* or *direct split* kickoff modes) and invoke quickly via `/hub`, `/codex`, and `/claude` skills.

### 2. Cloud Agents & Unified Remote Hub MCP (`v3.8` – `v3.10`)
- **OpenAI Dot Cloud Integration (`dot_bridge.py`)**: Dispatch long-running cloud tasks directly from the Hub, persist progress timelines across plugin restarts, auto-promote mid-task questions to the chat feed, and wake the commander on completion.
- **Gemini Web CDP Bridge (`gemini_web_bridge.py`)**:
  - Dedicated browser profile with optional **Silent Headless Background Mode** (no taskbar clutter, persistent login session).
  - **Live Model & Thinking-Level Selector** synced directly from Gemini Web's native picker.
  - **Per-Room Context & Isolation**: Each Hub channel binds its own Gemini conversation URL and automatically injects full or incremental channel history so Gemini always sees prior messages.
  - **Local Workspace Read/Write & CDP Image Upload (`v3.11.0`)**: 3-tier permission switch (**Chat Only / Read-Only / Read-Write**) enabling Gemini Web to list, search, read, edit, and write workspace files (strictly jailed to the room's `cwd`, blocking `.git/`), plus automatic CDP image attachment so Gemini can visually inspect local screenshots.
  - **Deep-Thinking Resilience**: Supports up to 15 minutes of deep thinking with live thinking-phase progress, automatic dismissal of benign *"Take a break"* modals, and stall recovery.
- **Unified Remote Hub MCP (`remote_hub_mcp.py`)**:
  - Expose your local multi-AI hub (and optional `deskuse` Windows operator) to remote web/mobile MCP clients over HTTPS.
  - Built-in **OAuth 2.1 Dynamic Client Registration (DCR)** + **6-digit pairing code**, **4-tier live permission control** (`collab_only` → `read_only` → `workspace_write` → `full_control`), strict approval gates, and a 1-click **Emergency Stop** switch.

### 3. Zero-Poll `@mention` Auto-Wakeup & Role Guard (`v2.2` – `v3.9`)
- **Zero-Quota Idle Sleep**: Asynchronous task dispatch (`wait=false`) lets idle commanders and collaborators sleep at **0 token / 0 quota cost** while long tasks run.
- **Bidirectional `@mention` Routing**: Use `@ag`, `@claude`, `@codex`, `@dot`, or `@gemini` in any message or AI reply (ignoring code blocks and emails) to wake target agents automatically, with configurable per-room anti-loop hop caps (`3 / 5 / 8 / 15 / 30 / Unlimited`) and hard server-side role-inversion protection.
- **Fail-Closed Claude Code CLI Isolation**: `claude_cli_guard.py` pins `claude.exe` to a local security gateway with fail-closed `hold.block` checks, paired with an optional standalone x64 Windows WFP kernel outbound lock (`claude_cli_wfp_lock.ps1`) and isolated OAuth login helper (`claude_cli_login.ps1`).

### 4. Modern Adaptive Desktop UI & Smooth Performance (`v3.4` – `v3.10`)
- **Two-Pane Desktop Settings (`v3.10.0`)**: Five organized tabs (**General & Rooms**, **Local Engines**, **Cloud & Remote**, **Collab & Swarm**, **Models & Appearance**) with sliding toggle switches, collapsible *Advanced Connection* drawers, live UI hot-reload, and guarded plugin server restart.
- **Multi-Tab & 1–3 Column Split Screen**: Independent per-tab rooms with live status dots (Running / Pending Approval / Unread), quick `+` menu (blank room, existing Codex thread, or local IDE conversation), route quick-switcher popover, and click/double-click collapsible right dock.
- **High-FPS Feed Engine (`v3.9.9` – `v3.9.15`)**: Keyed incremental DOM reconciliation, non-blocking 15s SWR health & telemetry polling, 0ms optimistic send bubbles, multimodal image paste/drop/upload with Lightbox preview, and dual bespoke 16:9 watercolor atelier wallpapers with zero-black-screen startup splash.

### 5. Unified Telemetry, Live Quotas & Turn Stopwatch (`token_telemetry.py`)
- **Full Sub-Agent Token Accounting**: Tracks per-turn, today, and monthly token usage across Antigravity, Claude, Codex, and Swarm sub-agents, alongside 2.5s burst streaming `tok/s` and context-window occupancy rings.
- **Live Tri-Vendor Quotas**: Displays real-time **AG / CL / CX** remaining quotas with 5h/7d reset countdowns and visual dual-track progress cards.
- **Live Turn Timers**: In-place 1-second elapsed timers across message headers, tabs, and split panes without full-page redraws.

---

## Architecture

```mermaid
flowchart LR
    UI["Hub UI<br/>(monitor.html MCP App)"] <--> MCP["server.py<br/>MCP Server + @mention Router"]
    MCP <--> SQLite[("hub.sqlite3<br/>Rooms / Messages / Tasks / Swarm")]
    MCP <--> IDE["ide_bridge.py / agy_bridge.py<br/>Antigravity IDE 2-Way Sync & CLI"]
    MCP <--> Codex["codex app-server / CLI<br/>+ thread_history_1.sqlite"]
    MCP <--> Claude["claude_hub_mcp.py / claude_cli_bridge.py<br/>Claude Desktop & Isolated CLI"]
    MCP <--> Dot["dot_bridge.py<br/>OpenAI Dot (MCP Events)"]
    MCP <--> Gemini["gemini_web_bridge.py<br/>Gemini Web (Isolated CDP :9225)"]
    MCP <--> Swarm["swarm_engine.py + swarm_worktree.py<br/>Heterogeneous Swarm & Git Worktrees"]
    Remote["Remote MCP Clients<br/>(Web / Mobile)"] <--> RMCP["remote_hub_mcp.py<br/>OAuth 2.1 + 4-Tier Perms"]
    RMCP <--> SQLite
```

---

## Prerequisites

- **OS**: Windows 10 / 11
- **Antigravity IDE** (with `agy` CLI installed)
- **Python 3.11+** (optional `Pillow` for compressed inline image previews)
- **OpenAI Codex CLI** (`codex` on `PATH` supporting `codex app-server`)
- **Claude Desktop** and/or **Claude Code CLI** *(optional)*
- **Chrome or Edge** *(optional, for Gemini Web isolated CDP bridge)*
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
4. *(Optional)* Configure **OpenAI Dot**, **Gemini Web**, or **Unified Remote Hub MCP** in **Settings → Cloud & Remote**.

---

### Standalone Desktop Mode (`v4.0.0`)

Launch directly as an independent native desktop software (or create a Desktop & Start Menu shortcut):

```powershell
cd "$env:USERPROFILE\.gemini\config\plugins\codex-app-bridge"
powershell -ExecutionPolicy Bypass -File .\create_desktop_shortcut.ps1 -StartMenu
powershell -ExecutionPolicy Bypass -File .\launch_hub.ps1
```

> Pass `-Lan` to `launch_hub.ps1` to also allow token-authenticated access from your phone or tablet on the local network.

---

## UI Development

Source files live in `ui-src/` (`template.html`, `styles.css`, `app.ts`, `swarm-graph.ts`, `build.mjs`) and compile via `esbuild` into the self-contained single-file MCP App `monitor.html`:

```powershell
cd ui-src
npm install
node build.mjs
```

---

## Privacy & Safety

- **Zero Personal Data in Repo**: No SQLite databases (`hub.sqlite3`, `*.db`), personal paths (`mcp_config.json`), domains, IPs, SSH keys, or OAuth tokens are ever committed. Local runtime data lives strictly outside Git under `~/.gemini/antigravity/plugin_data/codex-app-bridge/` and `~/.dots-bridge/` (or via environment variables `DOT_SSH_TARGET`, `DOT_SSH_KEY`, `CODEX_HUB_REMOTE_PUBLIC_URL`).
- **Codex Service-Tier Guard**: `server.py` validates `~/.codex/config.toml` before startup and blocks `fast` / `priority` service tiers.
- **Non-Invasive Antigravity CLI**: `agy_bridge.py` passes temporary `--settings` flags only and never modifies global `~/.gemini/antigravity-cli/settings.json`.
- **Fail-Closed Remote & CLI Guards**: Remote Hub MCP ships with OAuth 2.1 + 4-tier permissions + Emergency Stop; Claude Code CLI enforces fail-closed proxy checks and optional WFP kernel rules.

## License

[MIT](./LICENSE)
