<#
.SYNOPSIS
    Launch Claude Code CLI (`claude.exe`) inside the fail-closed 127.0.0.1:27894 network guard for OAuth login or interactive check.
.DESCRIPTION
    Verifies that ~/.claude-network-guard's fail-closed HTTP CONNECT proxy (127.0.0.1:27894) is running and
    `status.json` reports `allowed = true`, then starts `claude.exe` with HTTP/HTTPS/ALL_PROXY locked to
    127.0.0.1:27894, NY timezone/locale, and telemetry disabled. Sets BROWSER=none so you can paste the OAuth
    login URL directly into your isolated Claude privacy browser without leaking through your default browser.
#>
param(
    [string]$ClaudeExe = "",
    [string]$ProxyUrl = "http://127.0.0.1:27894"
)

$ErrorActionPreference = "Stop"
$GuardRoot = Join-Path $env:USERPROFILE ".claude-network-guard"

if (-not $ClaudeExe) {
    $candidates = @(
        (Join-Path $env:USERPROFILE ".local\bin\claude.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\claude-code\claude.exe")
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { $ClaudeExe = $c; break }
    }
    if (-not $ClaudeExe) {
        $cmd = Get-Command claude.exe -ErrorAction SilentlyContinue
        if ($cmd) { $ClaudeExe = $cmd.Source }
    }
}
if (-not $ClaudeExe -or -not (Test-Path $ClaudeExe)) {
    throw "未找到 claude.exe，请先安装 Claude Code CLI。"
}

if (Test-Path (Join-Path $GuardRoot "guard.py")) {
    if (Test-Path (Join-Path $GuardRoot "hold.block")) {
        throw "已中止：检测到 hold.block 手动断网锁处于开启状态。"
    }
    $ok = $false
    $exitIp = ""
    for ($i = 0; $i -lt 10; $i++) {
        $tcp = Test-NetConnection -ComputerName 127.0.0.1 -Port 27894 -WarningAction SilentlyContinue
        if ($tcp.TcpTestSucceeded -and (Test-Path (Join-Path $GuardRoot "status.json"))) {
            try {
                $st = Get-Content (Join-Path $GuardRoot "status.json") -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($st.allowed -eq $true -and ($st.environment_transmission_state -eq "permitted" -or -not $st.environment_transmission_state)) {
                    $ok = $true
                    $exitIp = [string]$st.exit_ip
                    break
                }
            } catch {}
        }
        Start-Sleep -Milliseconds 500
    }
    if (-not $ok) {
        throw "已中止（Fail-Closed）：安全网关 127.0.0.1:27894 未放行，请先启动「Claude 安全联网」并确认出口绿灯。"
    }
    Write-Host "[OK] 安全网关已验证放行 (127.0.0.1:27894 -> 固定出口 $exitIp)" -ForegroundColor Green
}

$env:HTTP_PROXY = $ProxyUrl
$env:HTTPS_PROXY = $ProxyUrl
$env:ALL_PROXY = $ProxyUrl
$env:http_proxy = $ProxyUrl
$env:https_proxy = $ProxyUrl
$env:all_proxy = $ProxyUrl
$env:NO_PROXY = "127.0.0.1,localhost"
$env:no_proxy = "127.0.0.1,localhost"
$env:TZ = "America/New_York"
$env:LANG = "en_US.UTF-8"
$env:LC_ALL = "en_US.UTF-8"
$env:CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = "1"
$env:DISABLE_TELEMETRY = "1"
$env:DISABLE_ERROR_REPORTING = "1"
$env:CLAUDE_CODE_DISABLE_AUTOUPDATER = "1"
# Do NOT auto-launch your unprotected system default browser during OAuth:
# copy the printed login URL and open it in your isolated Claude Brave/Edge privacy browser!
$env:BROWSER = "none"

Write-Host ""
Write-Host "提示：下面将打印 Claude 订阅 OAuth 登录链接，请复制该链接到「Claude 隔离隐私浏览器」中完成登录授权。" -ForegroundColor Cyan
Write-Host "正在隔离环境下发起登录 ($ClaudeExe auth login --claudeai)..." -ForegroundColor Cyan
& $ClaudeExe auth login --claudeai
