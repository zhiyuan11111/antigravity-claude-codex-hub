<#
.SYNOPSIS
  One-click installer for Antigravity-Claude-Codex Hub (多端协同台).
.DESCRIPTION
  1. Generates a machine-specific mcp_config.json pointing to this plugin directory.
  2. Optionally registers the zero-dependency `collab-hub` MCP server in Claude Desktop's claude_desktop_config.json.
  3. Verifies Python 3.11+, Codex CLI, and Antigravity CLI availability.
#>
[CmdletBinding()]
param(
    [string]$PythonPath = "",
    [switch]$SkipClaudeConfig,
    [switch]$RebuildUi
)

$ErrorActionPreference = "Stop"

$PluginDir = (Resolve-Path $PSScriptRoot).Path
$PluginDirUnix = $PluginDir -replace "\\", "/"

Write-Host "=== Antigravity-Claude-Codex Hub (多端协同台) Installer ===" -ForegroundColor Cyan
Write-Host "Plugin directory: $PluginDir"

# 1. Resolve Python executable
if (-not $PythonPath) {
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pyCmd) {
        $PythonPath = $pyCmd.Source
    } else {
        throw "Python 3.11+ not found on PATH. Pass -PythonPath 'C:\path\to\python.exe' or install Python."
    }
}
$pyVer = & $PythonPath -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
Write-Host "Python: $PythonPath (v$pyVer)" -ForegroundColor Green

# 2. Optionally rebuild monitor.html from ui-src/
if ($RebuildUi) {
    Write-Host "Rebuilding monitor.html from ui-src/..." -ForegroundColor Yellow
    Push-Location (Join-Path $PluginDir "ui-src")
    try {
        if (-not (Test-Path "node_modules")) {
            npm ci
        }
        node build.mjs
    } finally {
        Pop-Location
    }
}

# 3. Generate mcp_config.json for Antigravity
$mcpConfigPath = Join-Path $PluginDir "mcp_config.json"
$mcpConfig = [ordered]@{
    mcpServers = [ordered]@{
        codex = [ordered]@{
            command = "python"
            args    = @("-u", "$PluginDirUnix/server.py")
            cwd     = $PluginDirUnix
        }
    }
}
$mcpConfig | ConvertTo-Json -Depth 5 | Set-Content -Path $mcpConfigPath -Encoding UTF8
Write-Host "Generated: $mcpConfigPath" -ForegroundColor Green

# 4. Optionally register `collab-hub` in Claude Desktop config (non-destructive merge)
if (-not $SkipClaudeConfig) {
    $claudeCfgDir = Join-Path $env:APPDATA "Claude"
    $claudeCfgPath = Join-Path $claudeCfgDir "claude_desktop_config.json"
    if (Test-Path $claudeCfgDir) {
        $cfgObj = @{}
        if (Test-Path $claudeCfgPath) {
            try {
                $raw = Get-Content -Path $claudeCfgPath -Raw -Encoding UTF8
                if ($raw.Trim()) {
                    $cfgObj = $raw | ConvertFrom-Json -AsHashtable
                }
            } catch {
                Write-Warning "Could not parse existing $claudeCfgPath; skipping Claude Desktop auto-config."
                $cfgObj = $null
            }
        }
        if ($null -ne $cfgObj) {
            if (-not $cfgObj.ContainsKey("mcpServers") -or -not ($cfgObj["mcpServers"] -is [hashtable])) {
                $cfgObj["mcpServers"] = @{}
            }
            $cfgObj["mcpServers"]["collab-hub"] = [ordered]@{
                command = $PythonPath
                args    = @("-u", (Join-Path $PluginDir "claude_hub_mcp.py"))
            }
            $cfgObj | ConvertTo-Json -Depth 8 | Set-Content -Path $claudeCfgPath -Encoding UTF8
            Write-Host "Registered 'collab-hub' in: $claudeCfgPath" -ForegroundColor Green
        }
    } else {
        Write-Host "Claude Desktop config directory not found ($claudeCfgDir); skipping Claude registration." -ForegroundColor DarkYellow
    }
}

# 5. Prerequisite checks
$codexCmd = Get-Command codex -ErrorAction SilentlyContinue
if ($codexCmd) {
    Write-Host "Codex CLI: $($codexCmd.Source)" -ForegroundColor Green
} else {
    Write-Warning "Codex CLI ('codex') not found on PATH. Install OpenAI Codex CLI to enable Codex app-server."
}

$agyCmd = Get-Command agy -ErrorAction SilentlyContinue
if ($agyCmd) {
    Write-Host "Antigravity CLI: $($agyCmd.Source)" -ForegroundColor Green
} else {
    Write-Host "Antigravity CLI ('agy') not found on PATH (will auto-probe standard install paths)." -ForegroundColor DarkYellow
}

Write-Host ""
Write-Host "Installation complete!" -ForegroundColor Cyan
Write-Host "Next steps:"
Write-Host "  1. Ensure this folder is located at: $env:USERPROFILE\.gemini\config\plugins\codex-app-bridge"
Write-Host "  2. Enable '多端协同台' in Antigravity Customizations / Plugins Manager."
Write-Host "  3. Restart Claude Desktop (if using Claude planning) so 'collab-hub' loads."
