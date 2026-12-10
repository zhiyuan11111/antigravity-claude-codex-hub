param(
    [switch]$Lan,
    [switch]$DaemonOnly,
    [int]$Port = 8768
)

$ErrorActionPreference = "SilentlyContinue"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
$py = if ($pyw) { $pyw } else { (Get-Command python.exe -ErrorAction SilentlyContinue).Source }
if (-not $py) {
    Write-Error "未找到 Python 3（请确认 python.exe 已加入 PATH）。"
    exit 1
}

$argsList = @((Join-Path $root "standalone_app.py"), "--port", "$Port")
if ($Lan) { $argsList += "--lan" }
if ($DaemonOnly) { $argsList += "--daemon" }

Start-Process -FilePath $py -ArgumentList $argsList -WorkingDirectory $root -WindowStyle Hidden
