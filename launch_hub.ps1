param(
    [switch]$Lan,
    [switch]$DaemonOnly,
    [int]$Port = 8768
)

$ErrorActionPreference = "SilentlyContinue"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

# Prefer isolated desktop-venv (with native WebView2 pywebview) for zero-browser native desktop window
$venvPyw = Join-Path $env:USERPROFILE ".gemini\antigravity\plugin_data\codex-app-bridge\desktop-venv\Scripts\pythonw.exe"
$venvPy = Join-Path $env:USERPROFILE ".gemini\antigravity\plugin_data\codex-app-bridge\desktop-venv\Scripts\python.exe"
$sysPyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
$sysPy = (Get-Command python.exe -ErrorAction SilentlyContinue).Source

$py = if (Test-Path $venvPyw) { $venvPyw } elseif (Test-Path $venvPy) { $venvPy } elseif ($sysPyw) { $sysPyw } else { $sysPy }
if (-not $py) {
    Write-Error "未找到 Python 3（请确认 python.exe 已加入 PATH）。"
    exit 1
}

$argsList = @((Join-Path $root "standalone_app.py"), "--port", "$Port")
if ($Lan) { $argsList += "--lan" }
if ($DaemonOnly) { $argsList += "--daemon" }

Start-Process -FilePath $py -ArgumentList $argsList -WorkingDirectory $root -WindowStyle Hidden
