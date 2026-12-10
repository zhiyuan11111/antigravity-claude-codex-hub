param(
    [string]$ShortcutName = "多端协同台",
    [switch]$StartMenu
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$vbsPath = Join-Path $root "launch_hub.vbs"
$icoPath = Join-Path $root "hub_icon.ico"

# Ensure isolated desktop-venv with native WebView2 (`pywebview`) is ready for zero-browser desktop window
$venvDir = Join-Path $env:USERPROFILE ".gemini\antigravity\plugin_data\codex-app-bridge\desktop-venv"
if (-not (Test-Path (Join-Path $venvDir "Scripts\python.exe"))) {
    Write-Output "Initializing isolated native WebView2 runtime venv..."
    python -m venv $venvDir
}
$venvPy = Join-Path $venvDir "Scripts\python.exe"
$venvPip = Join-Path $venvDir "Scripts\pip.exe"
if (Test-Path $venvPy) {
    & $venvPy -c "import webview" 2>$null
    if ($LASTEXITCODE -ne 0 -and (Test-Path $venvPip)) {
        Write-Output "Installing pywebview into isolated desktop-venv..."
        & $venvPip install --quiet pywebview
    }
}

# Generate a crisp native .ico from the anime avatar if Pillow is available
python -c "
import pathlib, sys
root = pathlib.Path(r'$root')
ico = root / 'hub_icon.ico'
try:
    from PIL import Image
    candidates = [
        root / 'ui-src' / 'assets' / 'avatar_ag.webp',
        root / 'ui-src' / 'assets' / 'avatar_ag.png',
        root / 'ui-src' / 'assets' / 'trio_bg.webp',
    ]
    src = next((p for p in candidates if p.is_file()), None)
    if src:
        im = Image.open(src).convert('RGBA')
        w, h = im.size
        side = min(w, h)
        left = (w - side) // 2
        top = (h - side) // 2
        im = im.crop((left, top, left + side, top + side))
        im.save(ico, format='ICO', sizes=[(256,256),(128,128),(64,64),(48,48),(32,32),(16,16)])
        print('Generated icon:', ico)
except Exception as e:
    print('Icon generation skipped:', e)
"

$WshShell = New-Object -ComObject WScript.Shell
$desktopDir = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktopDir "$ShortcutName.lnk"

$sc = $WshShell.CreateShortcut($lnkPath)
$sc.TargetPath = "$env:SystemRoot\System32\wscript.exe"
$sc.Arguments = "`"$vbsPath`""
$sc.WorkingDirectory = $root
$sc.Description = "多端协同台 · 独立桌面软件 (Antigravity + Claude + Codex + Dot + Gemini)"
if (Test-Path $icoPath) {
    $sc.IconLocation = "$icoPath,0"
}
$sc.Save()
Write-Output "Created Desktop shortcut: $lnkPath"

if ($StartMenu) {
    $smDir = Join-Path ([Environment]::GetFolderPath("Programs")) "多端协同台"
    New-Item -ItemType Directory -Force -Path $smDir | Out-Null
    $smLnk = Join-Path $smDir "$ShortcutName.lnk"
    Copy-Item -Force $lnkPath $smLnk
    Write-Output "Created Start Menu shortcut: $smLnk"
}
