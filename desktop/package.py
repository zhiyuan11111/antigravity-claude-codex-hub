"""Zip a new desktop build and check the extracted launcher in an empty Windows profile."""
import argparse
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import time
import zipfile


def check_archive(archive, temp):
    with zipfile.ZipFile(archive) as z:
        z.extractall(temp)
    home = temp / "用户 A"
    root = temp / "MultiAIHub"
    version = json.loads((root / "app/plugin.json").read_text("utf-8-sig"))["version"]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "PATHEXT",
           "ProgramData", "ProgramFiles", "ProgramFiles(x86)", "PROCESSOR_ARCHITECTURE",
           "NUMBER_OF_PROCESSORS") if k in os.environ}
    system = Path(env["WINDIR"])
    env.update(PATH=os.pathsep.join(map(str, (system / "System32", system))),
               USERPROFILE=str(home), HOME=str(home), MULTIAI_PORT=str(port))
    for var in ("LOCALAPPDATA", "APPDATA", "TEMP", "TMP"):
        (home / var).mkdir(parents=True)
        env[var] = str(home / var)
    data = home / "LOCALAPPDATA/MultiAIHub"
    token = ""

    def request(method, path):
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
            client.request(method, path, headers={"Authorization": "Bearer " + token})
            response = client.getresponse()
            if response.status != 200:
                raise RuntimeError(f"{method} {path} failed with HTTP {response.status}")
            return response.read()

    process = subprocess.Popen([root / "多端协同台.exe", "--no-window"], cwd=home, env=env,
                               creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        deadline = time.monotonic() + 55
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"Desktop exited early with code {process.returncode}")
            try:
                token = (data / "standalone_token.txt").read_text("utf8").strip()
                if token:
                    health = json.loads(request("GET", "/health"))
                    break
            except OSError:
                pass
            time.sleep(.2)
        else:
            raise TimeoutError("Extracted desktop did not start")
        if (not health.get("independent") or health["host"] != "127.0.0.1"
                or health["port"] != port or health["version"] != version):
            raise RuntimeError("Unexpected desktop identity")
        html = request("GET", "/")
        if any(x not in html for x in (b"workerCommitField", b"window.__HUB_STANDALONE__", f"v{version}".encode())):
            raise RuntimeError("Missing desktop UI or version")
        with closing(sqlite3.connect((data / "hub.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT count(*) FROM messages").fetchone()[0] or db.execute("SELECT count(*) FROM tasks").fetchone()[0]:
                raise RuntimeError("New installation contains history")
        print(f"Extracted v{version} OK, independent launcher, UI {len(html)} bytes, empty profile")
    finally:
        if token and process.poll() is None:
            request("POST", "/api/shutdown")
        if process.wait(timeout=20):
            raise RuntimeError("Desktop returned a nonzero status")


def package(build, archive):
    if not (build / "多端协同台.exe").is_file() or archive.is_relative_to(build):
        raise ValueError("Use a clean desktop build and put the zip outside it")
    denied = {".env", "desktop-link.json", "standalone_token.txt", "mcp_config.json", "handover.md"}
    suffixes = (".log", ".db", ".sqlite", ".sqlite3", "-shm", "-wal", ".pyc", ".pfx", ".key")
    archive.parent.mkdir(exist_ok=True, parents=True)
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(build.rglob("*")):
            if p.is_symlink() or p.is_junction() or p.name.lower() in denied or p.name.lower().endswith(suffixes):
                raise ValueError(f"Unexpected local data or link in build: {p.name}")
            if p.is_file():
                z.write(p, Path("MultiAIHub") / p.relative_to(build))
    with tempfile.TemporaryDirectory(prefix="换机测试 ") as temp:
        check_archive(archive, Path(temp))
    with archive.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    archive.with_name("SHA256.txt").write_bytes(f"{digest}  {archive.name}\n".encode())
    print(f"{archive.name} {archive.stat().st_size} bytes SHA256 {digest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("build", type=Path)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    package(args.build.resolve(), args.archive.resolve())
