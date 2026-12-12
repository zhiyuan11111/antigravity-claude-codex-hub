"""Independent desktop entry. Never reuse an IDE plugin's data, token, or listener."""
from __future__ import annotations
import os
from pathlib import Path
import sys
import time
import traceback


def configure():
    root = Path(os.environ.get("MULTIAI_HOME") or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "MultiAIHub").resolve()
    root.mkdir(parents=True, exist_ok=True)
    workspace = root / "Workspace"
    workspace.mkdir(exist_ok=True)
    os.environ.update(COLLAB_DESKTOP_HOME=str(root), COLLAB_HUB_DB=str(root / "hub.sqlite3"),
                      CODEX_HUB_DEFAULT_CWD=str(workspace), CODEX_HUB_HTTP_HOST="127.0.0.1",
                      CODEX_HUB_HTTP_PORT=os.environ.get("MULTIAI_PORT", "18768"))
    for key in ("CODEX_HUB_STANDALONE_TOKEN", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN",
                "ANTIGRAVITY_CONVERSATION_ID"):
        os.environ.pop(key, None)
    return root


if __name__ == "__main__":
    root = configure()
    try:
        if "--relaunch" in sys.argv:
            sys.argv.remove("--relaunch")
            time.sleep(1.5)
        import standalone_app
        standalone_app.main()
    except Exception as exc:
        with (root / "startup.log").open("a", encoding="utf8") as fp:
            traceback.print_exc(file=fp)
        if os.name == "nt" and not set(sys.argv) & {"--daemon", "--no-window"}:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, str(exc) + "\n" + str(root / "startup.log"), "多端协同台启动失败", 16)
        raise
