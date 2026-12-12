"""Run each unittest module under its own profile, independent of installed desktop pairing."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def run(module: Path) -> bool:
    with tempfile.TemporaryDirectory(prefix="hub_tests_") as profile:
        # Set this before hub_store imports and reads the paired profile's default policy.
        env = dict(os.environ, COLLAB_HUB_DB=str(Path(profile) / "hub.sqlite3"))
        env.pop("COLLAB_DESKTOP_HOME", None)
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "unittest", "discover",
             "-s", "tests", "-p", module.name],
            env=env, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace",
        )
        print(f"--- {module.name} ---\n{result.stdout}", flush=True)
        return result.returncode == 0


if __name__ == "__main__":
    modules = sorted((ROOT / "tests").glob("test_*.py"))
    if not modules:
        raise SystemExit("No tests found")
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run, modules))
    raise SystemExit(0 if all(results) else 1)
