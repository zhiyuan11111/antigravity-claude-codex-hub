"""Build in a new directory. No IDE, project DB, local account or per-user package is copied."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

SOURCE = Path(__file__).resolve().parents[1]
MODULES = """
agy_bridge claude_cli_bridge claude_cli_guard claude_hub_mcp claude_wakeup
cli_auth_service codex_cli_bridge desktop_entry dot_bridge forge gemini_web_bridge
git_checkpoint_service git_review hub_http_server hub_store hub_swarm_mcp ide_bridge
model_gateway remote_hub_mcp selective_restore server standalone_app swarm_council
swarm_engine swarm_flow swarm_private swarm_prompts swarm_worktree terminal_host
token_telemetry turn_control usage_reconciliation win_tray workspace_editor
""".split()
RESOURCES = ("monitor.html", "hub_icon.ico", "LICENSE", "plugin.json", "claude_cli_login.ps1",
             "claude_cli_wfp_lock.ps1")


def build(out, deps):
    prefix = Path(sys.base_prefix)
    out.mkdir(parents=True, exist_ok=False)
    runtime = out / "runtime"
    app = out / "app"
    runtime.mkdir()
    app.mkdir()
    for name in ("python.exe", "pythonw.exe", "LICENSE.txt"):
        shutil.copy2(prefix / name, runtime / name)
    for file in prefix.glob("*.dll"):
        shutil.copy2(file, runtime / file.name)
    skip = shutil.ignore_patterns("__pycache__", "*.pyc", "site-packages", "idlelib", "ensurepip",
                                  "test", "tests", "tkinter", "turtledemo", "sitecustomize.py", "usercustomize.py")
    for name in ("DLLs", "Lib"):
        shutil.copytree(prefix / name, runtime / name, ignore=skip)
    shutil.copytree(deps, runtime / "Lib" / "site-packages",
                    ignore=shutil.ignore_patterns("bin", "__pycache__", "*.pyc"))
    for name in [f"{module}.py" for module in MODULES] + list(RESOURCES):
        shutil.copy2(SOURCE / name, app / name)
    # The PowerShell helper owns this generated source. A clean clone has no local .cs cache.
    script = (app / "claude_cli_wfp_lock.ps1").read_text("utf-8-sig")
    _, marker, body = script.partition("$CSharpSource = @'\n")
    code, end, _ = body.partition("\n'@")
    if not marker or not end or "class ClaudeCliWfpLock" not in code:
        raise ValueError("Embedded Claude helper source is missing")
    helper = app / "ClaudeCliWfpLock.cs"
    helper.write_text(code, encoding="utf-8")
    shutil.copy2(SOURCE / "desktop" / "README.md", out / "使用说明.md")
    shutil.copy2(SOURCE / "desktop" / "README.md", app / "README.zh-CN.md")
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    cmd = [str(compiler), "/nologo", "/platform:x64", "/optimize+"]
    subprocess.run(cmd + ["/target:winexe", "/r:System.Windows.Forms.dll", "/win32icon:hub_icon.ico",
                          "/out:" + str(out / "多端协同台.exe"), "DesktopLauncher.cs"], cwd=SOURCE, check=True)
    subprocess.run(cmd + ["/r:System.Web.Extensions.dll", "/out:" + str(app / "ClaudeCliWfpLock.exe"),
                          str(helper)], cwd=SOURCE, check=True)
    subprocess.run([str(runtime / "python.exe"), "-B", "-s", "-E", "-X", "utf8", "-c",
                    "import webview, sqlite3, ctypes, ssl, tzdata, sys; print(sys.version)"], cwd=app, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("destination", type=Path)
    parser.add_argument("--libs", type=Path, help="Prepared pip --target folder containing only requirements.txt dependencies")
    args = parser.parse_args()
    if os.name != "nt" or sys.version_info[:2] != (3, 12) or sys.maxsize < 2**32:
        parser.error("Use a clean 64-bit Windows CPython 3.12 distribution.")
    with tempfile.TemporaryDirectory() as staging:
        if not args.libs:
            subprocess.run([sys.executable, "-m", "pip", "install", "--target", staging, "--no-compile", "-r",
                            str(SOURCE / "desktop" / "requirements.txt")], check=True)
        build(args.destination.resolve(), args.libs.resolve() if args.libs else Path(staging))
