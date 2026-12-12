<div align="center">

# Antigravity-Claude-Codex Hub (`多端协同台`)

**5-AI Command, Heterogeneous Swarm, Git Checkpoints & Standalone Desktop/Web/Remote MCP Hub — unifying Antigravity, Claude, OpenAI Codex, OpenAI Dot, and Gemini Web as both an Antigravity MCP App and a standalone native desktop/web app.**

[![Version](https://img.shields.io/badge/version-4.5.0-4f8cff.svg)](https://github.com/zhiyuan11111/antigravity-claude-codex-hub/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-10b981.svg)](./LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows-0284c7.svg)](#prerequisites)

**English** | [简体中文](./README.zh-CN.md)

</div>

## Windows desktop v4.5.0

[Download Windows x64 ZIP](https://github.com/zhiyuan11111/antigravity-claude-codex-hub/releases/download/v4.5.0/MultiAIHub-Windows-x64.zip) · [SHA-256](https://github.com/zhiyuan11111/antigravity-claude-codex-hub/releases/download/v4.5.0/SHA256.txt) · [Desktop guide in Chinese](desktop/README.md)

Extract the entire archive and run `多端协同台.exe`. Open **模型 → 添加模型** to connect a running local model server or your own API. Python and the UI are bundled. Antigravity is optional. GitHub's Source code archives are for developers.

New rooms start with 32 seats and support up to 64. Configure dispatch approvals separately from local commits. In room settings, you can enable automatic local commits followed by independent review. Dispatchers and implementers cannot sign off on their own work. Merges and pushes require separate confirmation.

---

## Overview

Use the desktop app or the Antigravity side panel. Each room keeps its project, models, messages, approval settings and tasks together. Connect the clients you need.

| Agent | Module(s) | Capabilities |
|---|---|---|
| **Antigravity** | `ide_bridge.py`, `agy_bridge.py` | Per-room dual engine: **IDE Main Chat 2-Way Sync (`ide_chat`)** with strict anti-cross-talk `app.sendMessage` wakeups, or **Embedded `agy` CLI (`agy_cli`)** for headless background concurrency. |
| **Claude** | `claude_hub_mcp.py`, `claude_cli_bridge.py`, `claude_cli_guard.py` | Dual engine: **Claude Desktop** (`collab-hub` stdio MCP) or **Claude Code CLI** (isolated background streaming with fail-closed local proxy + optional Windows WFP kernel outbound lock), Read-Only Plan vs. Full-Access Execution, and full 28K/20K room context packing. |
| **OpenAI Codex** | `server.py`, `codex_cli_bridge.py` | Direct `codex app-server --stdio` and CLI modes with live streaming reasoning, terminal commands, file diffs, interactive approval/sandbox switching, and per-room service tier selection. |
| **OpenAI Dot** | `dot_bridge.py` | Cloud async agent via MCP Events (`dots-bridge`) with persistent in-flight progress timelines, mid-task question/mention promotion, bidirectional `@dot` / `@ag` auto-wakeup, and workspace activity radar. |
| **Gemini Web** | `gemini_web_bridge.py` | Isolated Chrome/Edge CDP bridge (`:9225`) with silent headless background mode, live model & thinking-level selector, per-room conversation isolation + context injection, **3-tier local workspace read/write tools & CDP image upload (`chat_only` / `read_only` / `read_write`)**, and 15-minute deep-thinking streaming. |

---

## Key Features

### 1. Standalone Desktop / Web / LAN App + System Tray + CLI Login Center (`v4.0` – `v4.1`)
- **Dual-Mode Architecture (`hub_http_server.py` + `standalone_app.py` + `win_tray.py`)**: Run inside Antigravity IDE's side pane (MCP App) **or** as an independent frameless native desktop software (`launch_hub.vbs` / Desktop shortcut via `create_desktop_shortcut.ps1`) complete with a zero-dependency **Windows System Tray** icon (left-click to pop up window, right-click for browser/LAN URL copy or clean daemon exit).
- **Zero-Polling Real-Time WebSocket (`/ws`)**: Pure-stdlib RFC 6455 WebSocket push server (`127.0.0.1:18768 desktop / 127.0.0.1:8768 plugin`, token-protected, optional `--lan` mode for phone/tablet browsers) broadcasts live message, room, Swarm, and streaming deltas instantly.
- **Five-Engine Account & CLI Login Center (`cli_auth_service.py`)**: Unified health & auth dashboard in **Settings → Local Engines** showing installed versions and masked login states for `agy`, `claude` (with fail-closed isolated OAuth login), `codex` (`codex login`), Gemini Web, and OpenAI Dot with 1-click login launchers.

### 2. Git review and local development tools

- Room-bound panel and Codex turns capture a hidden Git checkpoint before dispatch. Rewind requires an idle room, cancels queued work and detaches earlier sessions. Provider history remains with each provider.
- Review the working tree, two checkpoints, a branch or a commit. Send line feedback to a draft, commit selected files, or preview and confirm a push or same-repository GitHub PR. PR operations require an authenticated gh CLI.
- The local standalone window offers a workspace text editor and per-room Windows PowerShell terminals. Hiding the terminal keeps its session active. Ending it closes the attached processes. Editing and terminal RPCs are restricted to authenticated local loopback sessions.

### 3. Mixed-vendor and native swarms

- Direct kickoff accepts individual tasks or assigns source paths. A planning meeting produces a structured proposal. Automatic mode dispatches valid proposals once. Confirmation mode asks for fresh approval of the proposed tasks.
- Antigravity, Claude and Codex CLI workers share a board. When verification is enabled, the scheduler targets one reviewer per four authors within the room limit. Explicit worktree merges require an idle author, a clean checkout, a matching reviewed commit and the original target branch.
- Native mode hands `/swarm` to Antigravity in the IDE or prepares an interactive agy command for confirmation in the local terminal. Native members and usage remain managed by Antigravity.
- **4-Tab Swarm Console & Hexagonal Hive Graph** (`ui-src/swarm-graph.ts`): Switch between **Overview**, **Board**, **Members**, and **Graph** (live hexagonal Hive cluster map + `@mention` topology) inside either the main pane or collapsible right dock.
- **Each room has 32 Swarm seats by default.** Choose 1–64 seats in Settings → Collab & Swarm. On the first upgrade, old limits of 8 (including manually selected 8) become 32. Other limits are preserved, and you can select 8 again. Raising the limit launches no workers. Planners, implementers and verifiers keep their seats until retired, including while waiting or stopped. The coordinator, narrator and monitor use no seats. For batches, enter one assignment per line and check disk space before using separate worktrees.
- **Reusable Blueprint Presets**: Configure global or per-room default Swarm blueprints (including *meeting-then-spawn* or *direct split* kickoff modes) and invoke quickly via `/hub`, `/codex`, and `/claude` skills.

### 4. Cloud Agents & Unified Remote Hub MCP (`v3.8` – `v3.10`)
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

### 5. Zero-Poll `@mention` Auto-Wakeup & Role Guard (`v2.2` – `v3.9`)
- **Zero-Quota Idle Sleep**: Asynchronous task dispatch (`wait=false`) lets idle commanders and collaborators sleep at **0 token / 0 quota cost** while long tasks run.
- **Bidirectional `@mention` Routing**: Use `@ag`, `@claude`, `@codex`, `@dot`, or `@gemini` in any message or AI reply (ignoring code blocks and emails) to wake target agents automatically, with configurable per-room anti-loop hop caps (`3 / 5 / 8 / 15 / 30 / Unlimited`) and hard server-side role-inversion protection.
- **Fail-Closed Claude Code CLI Isolation**: `claude_cli_guard.py` pins `claude.exe` to a local security gateway with fail-closed `hold.block` checks, paired with an optional standalone x64 Windows WFP kernel outbound lock (`claude_cli_wfp_lock.ps1`) and isolated OAuth login helper (`claude_cli_login.ps1`).

### 6. Modern Adaptive Desktop UI & Smooth Performance (`v3.4` – `v3.10`)
- **Two-Pane Desktop Settings (`v3.10.0`)**: Five organized tabs (**General & Rooms**, **Local Engines**, **Cloud & Remote**, **Collab & Swarm**, **Models & Appearance**) with sliding toggle switches, collapsible *Advanced Connection* drawers, live UI hot-reload, and guarded plugin server restart.
- **Multi-Tab & 1–3 Column Split Screen**: Independent per-tab rooms with live status dots (Running / Pending Approval / Unread), quick `+` menu (blank room, existing Codex thread, or local IDE conversation), route quick-switcher popover, and click/double-click collapsible right dock.
- **High-FPS Feed Engine (`v3.9.9` – `v3.9.15`)**: Keyed incremental DOM reconciliation, non-blocking 15s SWR health & telemetry polling, 0ms optimistic send bubbles, multimodal image paste/drop/upload with Lightbox preview, and dual bespoke 16:9 watercolor atelier wallpapers with zero-black-screen startup splash.

### 7. Unified Telemetry, Live Quotas & Turn Stopwatch (`token_telemetry.py`)
- **Per-turn usage includes input and output.** Input already includes cached reads. Streaming speed (`tok/s`) measures output only. The monitor marks estimates with `~` and prefers final receipts when available.
- **Collaboration totals cover the room and its linked Swarm members.** Daily and monthly totals cover locally available Codex, Claude, and Antigravity usage in the selected time zone. Refresh directly from the usage popover. An asterisk marks incomplete data, and unsplit totals appear as unclassified. Dot and Gemini Web do not expose precise usage here. Refer to provider statements for billing.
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

- The unsigned desktop build targets Windows 10/11 x64 with .NET Framework 4.8 and Microsoft Edge WebView2. Check the ZIP against the SHA-256 file before use.
- Bring your own models, accounts and projects. Install Git for Windows for worktrees, commits and checkpoints. Install and sign in to any optional vendor clients you want to use.
- A new PC starts with an empty profile in `%LOCALAPPDATA%\MultiAIHub`. The archive does not transfer history, credentials, project paths or worktrees.
- The optional plugin requires Antigravity and Python 3.11+. Use Windows x64 Python 3.12 for desktop builds and Node.js 22+ for UI rebuilds only.

---

## Optional Antigravity plugin setup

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

### Launch the desktop from a plugin checkout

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

- The desktop package excludes local databases, access tokens and user settings. Online models receive tasks and any file content you authorize. Windows protects model keys for the current user. Keep databases, tokens and signed URLs private.
- Codex service tiers are configurable. Check provider pricing before selecting `fast` or `priority`.
- **Non-Invasive Antigravity CLI**: `agy_bridge.py` passes temporary `--settings` flags only and never modifies global `~/.gemini/antigravity-cli/settings.json`.
- **Fail-Closed Remote & CLI Guards**: Remote Hub MCP ships with OAuth 2.1 + 4-tier permissions + Emergency Stop; Claude Code CLI enforces fail-closed proxy checks and optional WFP kernel rules.

## License

[MIT](./LICENSE)
