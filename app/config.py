"""Runtime configuration, all overridable through environment variables."""
from __future__ import annotations

import os


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = int(raw)
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


DATA_DIR = os.environ.get("RAID4_DATA_DIR", "/data")
# Size of one on-disk slice (bytes). A logical stripe holds two slices.
STRIPE_SIZE = _int_env("RAID4_STRIPE_SIZE", 4096)
# Number of stripes per data disk, i.e. each data file has NUM_STRIPES slices.
NUM_STRIPES = _int_env("RAID4_NUM_STRIPES", 64)

DATA0 = "data0"
DATA1 = "data1"
PARITY = "parity"
ALL_DISKS = (DATA0, DATA1, PARITY)

DISK_FILES = {
    DATA0: "data0.img",
    DATA1: "data1.img",
    PARITY: "parity.img",
}

JOURNAL_PREFIX = "journal-"
JOURNAL_GLOB = "journal-*.log"
# Legacy single-file journal from early revisions; migrated on startup.
JOURNAL_FILE = "journal.log"

# Logical capacity exposed to clients: two data slices per logical stripe.
LOGICAL_CAPACITY = NUM_STRIPES * STRIPE_SIZE * 2
SLICE_BYTES = STRIPE_SIZE
