"""API-level tests exercised through a real uvicorn server over HTTP."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STRIPE = 256
NUM = 4
PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"


def _wait_until_up(timeout=15):
    deadline = time.time() + timeout
    last_err = None
    while time.time() < deadline:
        try:
            resp = httpx.get(f"{BASE}/health", timeout=1)
            if resp.status_code == 200:
                return
        except httpx.HTTPError as exc:
            last_err = exc
        time.sleep(0.2)
    raise RuntimeError(f"server did not start: {last_err}")


@pytest.fixture()
def server(tmp_path):
    env = {
        **os.environ,
        "RAID4_DATA_DIR": str(tmp_path),
        "RAID4_STRIPE_SIZE": str(STRIPE),
        "RAID4_NUM_STRIPES": str(NUM),
        "PYTHONPATH": WORKSPACE,
    }
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "app.main:app",
            "--host", "127.0.0.1", "--port", str(PORT),
        ],
        cwd=WORKSPACE, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        _wait_until_up()
        yield tmp_path
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def test_health_and_info(server):
    r = httpx.get(f"{BASE}/health")
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "healthy"
    assert body["writable"] is True
    assert sorted(body["present_disks"]) == ["data0", "data1", "parity"]
    info = httpx.get(f"{BASE}/info").json()
    assert info["logical_capacity"] == STRIPE * NUM * 2


def test_write_and_read_raw_and_json(server):
    payload = b"POST-THROUGH-API-12345"
    r = httpx.put(f"{BASE}/blocks", params={"offset": 16}, content=payload)
    assert r.status_code == 200
    assert r.json()["status"] == "committed"

    r = httpx.get(f"{BASE}/blocks", params={"offset": 16, "length": len(payload)})
    assert r.status_code == 200
    assert r.content == payload
    assert json.loads(r.headers["X-RAID4-Sources"])[0]["source"] == "direct"

    r = httpx.get(
        f"{BASE}/blocks",
        params={"offset": 16, "length": len(payload), "format": "json"},
    )
    assert r.json()["hex"] == payload.hex()

    r = httpx.put(
        f"{BASE}/blocks", params={"offset": 64},
        json={"hex": "cafebabe"},
    )
    assert r.status_code == 200
    r = httpx.get(f"{BASE}/blocks", params={"offset": 64, "length": 4})
    assert r.content == bytes.fromhex("cafebabe")


def test_slice_boundary_rejected(server):
    r = httpx.put(
        f"{BASE}/blocks", params={"offset": STRIPE - 2}, content=b"xxxxx"
    )
    assert r.status_code == 400
    r = httpx.put(f"{BASE}/blocks", params={"offset": 0}, content=b"")
    # httpx may send empty body; server must reject zero-length writes.
    assert r.status_code in (400,)


def test_concurrent_writes_same_stripe_both_visible(server):
    def do_write(offset, byte, count):
        return httpx.put(
            f"{BASE}/blocks", params={"offset": offset},
            content=bytes([byte]) * count, timeout=10,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f0 = pool.submit(do_write, 0, ord("X"), 64)          # data0, stripe 0
        f1 = pool.submit(do_write, STRIPE + 10, ord("Y"), 64)  # data1, stripe 0
        r0, r1 = f0.result(), f1.result()
    assert r0.status_code == r1.status_code == 200

    assert httpx.get(f"{BASE}/blocks",
                     params={"offset": 0, "length": 64}).content == b"X" * 64
    assert httpx.get(f"{BASE}/blocks",
                     params={"offset": STRIPE + 10, "length": 64}).content == b"Y" * 64
    view = httpx.get(f"{BASE}/stripes/0").json()
    assert view["xor_consistent"] is True


def test_degraded_restart_rejects_writes_but_serves_reads(server):
    httpx.put(f"{BASE}/blocks", params={"offset": 0},
              content=b"survive-the-restart").raise_for_status()
    # No live process management here: emulate by removing an image and
    # opening the engine directly in a short-lived subprocess instead.
    # (The full stop/remove/start flow is covered by demo.sh and its test.)
    from app import config
    os.remove(server / config.DISK_FILES["parity"])

    env = {
        **os.environ,
        "RAID4_DATA_DIR": str(server),
        "RAID4_STRIPE_SIZE": str(STRIPE),
        "RAID4_NUM_STRIPES": str(NUM),
        "PYTHONPATH": WORKSPACE,
    }
    code = (
        "from app.storage import RaidStorage;"
        "s=RaidStorage();"
        "print(s.health()['mode']);"
        "print(s.read(0,21)[0].decode());"
        "from app.storage import DegradedWriteError;"
        "import sys\n"
        "try:\n"
        " s.write(0,b'no')\n"
        " print('WRITE-ACCEPTED')\n"
        "except DegradedWriteError:\n"
        " print('WRITE-REJECTED')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], env=env,
        cwd=WORKSPACE, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "degraded" in proc.stdout
    assert "survive-the-restart" in proc.stdout
    assert "WRITE-REJECTED" in proc.stdout
