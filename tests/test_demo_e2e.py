"""Runs demo/demo.sh in local mode end-to-end and asserts every PASS/FAIL line."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENV_PY = os.path.join(WORKSPACE, ".venv", "bin", "python")


def test_demo_local_full_flow():
    data_dir = tempfile.mkdtemp(prefix="raid4-demo-")
    port = "8811"
    env = {
        **os.environ,
        "PORT": port,
        "DATA_DIR": data_dir,
        "LOCAL_PY": VENV_PY if os.path.exists(VENV_PY) else sys.executable,
        "PATH": os.environ.get("PATH", ""),
    }
    try:
        proc = subprocess.run(
            ["bash", os.path.join(WORKSPACE, "demo", "demo.sh"), "local"],
            cwd=WORKSPACE, env=env, capture_output=True, text=True,
            timeout=300,
        )
        print(proc.stdout)
        print(proc.stderr, file=sys.stderr)
        assert proc.returncode == 0, "demo.sh reported a failure"
        assert "[FAIL]" not in proc.stdout
        # Every assertion in the script printed PASS.
        assert proc.stdout.count("[PASS]") >= 20
        assert "all scenarios completed successfully" in proc.stdout
    finally:
        pid_file = os.path.join(data_dir, "service.pid")
        if os.path.exists(pid_file):
            pid = open(pid_file).read().strip()
            subprocess.run(["kill", pid], capture_output=True)
        shutil.rmtree(data_dir, ignore_errors=True)
