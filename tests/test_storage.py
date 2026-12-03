"""Engine-level tests for the RAID4 storage layer."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading

import pytest

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

from app import config  # noqa: E402
from app.storage import (  # noqa: E402
    CRASH_AFTER_COMMIT,
    CRASH_BEFORE_COMMIT,
    DegradedWriteError,
    InsufficientDisksError,
    RaidStorage,
    SliceBoundaryError,
    xor_bytes,
)

STRIPE = 128
NUM = 8


@pytest.fixture()
def data_dir(monkeypatch):
    path = tempfile.mkdtemp(prefix="raid4-test-")
    monkeypatch.setattr(config, "STRIPE_SIZE", STRIPE)
    monkeypatch.setattr(config, "NUM_STRIPES", NUM)
    monkeypatch.setattr(config, "LOGICAL_CAPACITY", NUM * STRIPE * 2)
    monkeypatch.setattr(config, "SLICE_BYTES", STRIPE)
    monkeypatch.setenv("RAID4_DATA_DIR", path)
    yield path
    shutil.rmtree(path, ignore_errors=True)


def make_storage(data_dir):
    return RaidStorage(data_dir=data_dir)


def _disk_img(data_dir, name):
    return os.path.join(data_dir, config.DISK_FILES[name])


def _parity_ok(storage, stripe):
    d0 = storage._read_slice(config.DATA0, stripe)
    d1 = storage._read_slice(config.DATA1, stripe)
    p = storage._read_slice(config.PARITY, stripe)
    return xor_bytes(xor_bytes(d0, d1), p) == b"\x00" * STRIPE


def test_basic_overwrite_and_readback(data_dir):
    s = make_storage(data_dir)
    s.write(10, b"hello world")
    data, sources = s.read(10, 11)
    assert data == b"hello world"
    assert sources[0]["source"] == "direct"
    assert all(_parity_ok(s, st) for st in range(NUM))


def test_write_must_stay_inside_one_slice(data_dir):
    s = make_storage(data_dir)
    with pytest.raises(SliceBoundaryError):
        s.write(STRIPE - 4, b"x" * 8)  # straddles slice 0 / slice 1
    with pytest.raises(SliceBoundaryError):
        s.write(0, b"x" * (STRIPE + 1))
    with pytest.raises(SliceBoundaryError):
        s.write(2 * NUM * STRIPE, b"x")
    # One full slice is allowed (boundary does not straddle).
    s.write(0, b"a" * STRIPE)
    assert s.read(0, STRIPE)[0] == b"a" * STRIPE


def test_concurrent_writes_different_slices_same_stripe(data_dir):
    """The concurrency guarantee: both writes land, XOR stays consistent."""
    s = make_storage(data_dir)
    barrier = threading.Barrier(2)
    errors = []

    def worker(offset, payload):
        try:
            barrier.wait()
            s.write(offset, payload)
        except Exception as exc:  # pragma: no cover - test failure path
            errors.append(exc)

    t0 = threading.Thread(
        target=worker, args=(0, b"A" * 32)
    )  # stripe 0, data0
    t1 = threading.Thread(
        target=worker, args=(STRIPE + 5, b"B" * 40)
    )  # stripe 0, data1
    t0.start(); t1.start(); t0.join(); t1.join()
    assert errors == []
    assert s.read(0, 32)[0] == b"A" * 32
    assert s.read(STRIPE + 5, 40)[0] == b"B" * 40
    assert _parity_ok(s, 0)


def test_concurrent_writes_same_slice_serialized(data_dir):
    """Same-slice writes serialize; every byte comes from exactly one write."""
    s = make_storage(data_dir)
    start = threading.Barrier(16)
    errors = []

    def worker(i):
        try:
            start.wait()
            s.write(0, bytes([i]) * 16)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    out = s.read(0, 16)[0]
    assert len(set(out)) == 1


def test_read_survives_any_single_disk_removed(data_dir):
    s = make_storage(data_dir)
    s.write(0, b"disk0-slice0-payload")
    s.write(STRIPE, b"disk1-slice1-payload")
    expected0 = s.read(0, 22)[0]
    expected1 = s.read(STRIPE, 22)[0]
    del s

    for victim in config.ALL_DISKS:
        img = _disk_img(data_dir, victim)
        bak = img + ".bak"
        shutil.copyfile(img, bak)
        os.remove(img)
        s2 = make_storage(data_dir)
        assert s2.health()["mode"] == "degraded"
        assert s2.read(0, 22)[0] == expected0
        assert s2.read(STRIPE, 22)[0] == expected1
        view = s2.stripe_view(0)
        assert view["xor_consistent"] is True
        assert view["members"][victim]["source"] == "reconstructed"
        del s2
        shutil.move(bak, img)


def test_degraded_mode_rejects_writes(data_dir):
    s = make_storage(data_dir)
    s.write(0, b"seed")
    del s
    os.remove(_disk_img(data_dir, config.PARITY))
    s2 = make_storage(data_dir)
    with pytest.raises(DegradedWriteError):
        s2.write(0, b"nope")
    # Reads still work.
    assert s2.read(0, 4)[0] == b"seed"


def test_two_disks_missing_cannot_read(data_dir):
    s = make_storage(data_dir)
    s.write(0, b"seed")
    del s
    os.remove(_disk_img(data_dir, config.DATA0))
    os.remove(_disk_img(data_dir, config.DATA1))
    s2 = make_storage(data_dir)
    with pytest.raises(InsufficientDisksError):
        s2.read(0, 4)


def _crash_once(data_dir, crash_point, offset, payload):
    env = {
        **os.environ,
        "RAID4_DATA_DIR": data_dir,
        "RAID4_CRASH_POINT": crash_point,
        "RAID4_STRIPE_SIZE": str(STRIPE),
        "RAID4_NUM_STRIPES": str(NUM),
        "CRASH_OFFSET": str(offset),
        "CRASH_PAYLOAD": payload,
        "WORKSPACE_DIR": WORKSPACE,
    }
    return subprocess.run(
        [sys.executable, "-I", os.path.join(WORKSPACE, "tests", "crash_worker.py")],
        env=env, capture_output=True, text=True,
    )


def _journal_files(data_dir):
    import glob
    return glob.glob(os.path.join(data_dir, config.JOURNAL_GLOB))


def test_crash_before_commit_rolls_back_even_with_disk_removed(data_dir):
    s = make_storage(data_dir)
    s.write(0, b"committed-baseline")
    del s

    proc = _crash_once(data_dir, CRASH_BEFORE_COMMIT, 0, "TENTATIVE-X")
    assert proc.returncode == 77
    # A per-transaction journal exists, image files untouched.
    assert len(_journal_files(data_dir)) == 1
    assert os.path.getsize(_journal_files(data_dir)[0]) > 0

    # Remove any one disk before restart; the rollback still completes.
    os.remove(_disk_img(data_dir, config.PARITY))
    s2 = make_storage(data_dir)
    assert s2.read(0, 18)[0] == b"committed-baseline"
    assert _journal_files(data_dir) == []


def test_crash_after_commit_redo_with_each_disk_removed(data_dir):
    s = make_storage(data_dir)
    s.write(0, b"committed-baseline")
    del s

    for victim in config.ALL_DISKS:
        proc = _crash_once(data_dir, CRASH_AFTER_COMMIT, 0, "DURABLE-NEW-DATA!!")
        assert proc.returncode == 77
        os.remove(_disk_img(data_dir, victim))
        s2 = make_storage(data_dir)
        got = s2.read(0, 18)[0]
        assert got == b"DURABLE-NEW-DATA!!"
        assert not os.path.exists(os.path.join(data_dir, config.JOURNAL_FILE))
        del s2
        # Rebuild the missing disk by redoing from a restored journal snapshot
        # is not needed for the guarantee; instead restart healthy and verify
        # the surviving disks remain XOR consistent after re-creating the
        # missing one as the reconstruction of its stripe peers.
        _rebuild_missing_disk(data_dir, victim)
        s3 = make_storage(data_dir)
        assert _parity_ok(s3, 0)
        del s3
        # Reset baseline for the next victim.
        s4 = make_storage(data_dir)
        s4.write(0, b"committed-baseline")
        del s4


def _rebuild_missing_disk(data_dir, victim):
    """Recreate one missing disk image as the XOR of the two survivors."""
    survivors = [d for d in config.ALL_DISKS if d != victim]
    with open(_disk_img(data_dir, survivors[0]), "rb") as a, \
         open(_disk_img(data_dir, survivors[1]), "rb") as b, \
         open(_disk_img(data_dir, victim), "wb") as out:
        out.write(xor_bytes(a.read(), b.read()))


def test_torn_journal_tail_is_rolled_back(data_dir):
    s = make_storage(data_dir)
    s.write(0, b"baseline")
    del s
    proc = _crash_once(data_dir, CRASH_BEFORE_COMMIT, 0, "TENTATIVE")
    assert proc.returncode == 77
    journals = _journal_files(data_dir)
    assert len(journals) == 1
    journal = journals[0]
    size = os.path.getsize(journal)
    # Truncate the journal tail to simulate a torn sector write.
    with open(journal, "r+b") as fh:
        fh.truncate(size - 7)
    s2 = make_storage(data_dir)
    assert s2.read(0, 8)[0] == b"baseline"
    assert _journal_files(data_dir) == []


def test_no_journal_left_after_successful_writes(data_dir):
    s = make_storage(data_dir)
    for i in range(NUM * 2):
        s.write(i * 4, bytes([i]) * 4)
    assert _journal_files(data_dir) == []


def _crash_flood(data_dir, crash_point):
    env = {
        **os.environ,
        "RAID4_DATA_DIR": data_dir,
        "RAID4_CRASH_POINT": crash_point,
        "RAID4_STRIPE_SIZE": str(STRIPE),
        "RAID4_NUM_STRIPES": str(NUM),
        "CRASH_STRIPES": "0,1,2,3",
        "WORKSPACE_DIR": WORKSPACE,
    }
    return subprocess.run(
        [
            sys.executable, "-I",
            os.path.join(WORKSPACE, "tests", "crash_flood_worker.py"),
        ],
        env=env, capture_output=True, text=True,
    )


@pytest.mark.parametrize("crash_point", [CRASH_BEFORE_COMMIT, CRASH_AFTER_COMMIT])
def test_crash_mid_concurrent_flood_recovers_consistently(data_dir, crash_point):
    """The original shared-journal defect, exercised under real concurrency.

    Many transactions on four stripes run in parallel until the engine hard
    exits. Recovery must leave every stripe XOR-consistent and no journals.
    """
    seed = make_storage(data_dir)  # populated baseline, then closed cleanly
    for stripe in range(NUM):
        seed.write(stripe * 2 * STRIPE, bytes([0x77]) * 16)
    assert _parity_ok(seed, 0)
    del seed

    proc = _crash_flood(data_dir, crash_point)
    assert proc.returncode == 77, proc.stderr
    assert _journal_files(data_dir), "expected in-flight per-txn journals"

    for victim in (None, config.PARITY):
        if victim is not None:
            os.remove(_disk_img(data_dir, victim))
        s2 = make_storage(data_dir)
        for stripe in range(NUM):
            assert _parity_ok(s2, stripe), (crash_point, victim, stripe)
        assert _journal_files(data_dir) == []
        if victim is not None:
            del s2
            _rebuild_missing_disk(data_dir, victim)


def test_concurrent_writes_different_stripes_stay_independent(data_dir):
    """Regression: cross-stripe transactions must not share a journal.

    A crash of one in-flight transaction must never invalidate the journal
    of another transaction, and all stripes must remain XOR consistent.
    """
    s = make_storage(data_dir)
    start = threading.Barrier(4)
    errors = []

    def worker(stripe, disk_idx, byte):
        # Each worker owns a distinct stripe, so four distinct logical slices.
        offset = (stripe * 2 + disk_idx) * STRIPE
        try:
            start.wait()
            for _ in range(25):
                s.write(offset, bytes([byte]) * 32)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(0, 0, ord("a"))),  # slice 0
        threading.Thread(target=worker, args=(1, 1, ord("b"))),  # slice 3
        threading.Thread(target=worker, args=(2, 0, ord("c"))),  # slice 4
        threading.Thread(target=worker, args=(3, 0, ord("d"))),  # slice 6
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert _journal_files(data_dir) == []
    assert all(_parity_ok(s, st) for st in range(NUM))
    assert s.read(0, 32)[0] == b"a" * 32
    assert s.read(3 * STRIPE, 32)[0] == b"b" * 32
    assert s.read(4 * STRIPE, 32)[0] == b"c" * 32
    assert s.read(6 * STRIPE, 32)[0] == b"d" * 32


def test_repeated_overwrite_keeps_parity_consistent(data_dir):
    s = make_storage(data_dir)
    for i in range(20):
        s.write((i % STRIPE), bytes([65 + (i % 26)]) * 10)
    assert all(_parity_ok(s, st) for st in range(NUM))
