#!/usr/bin/env python3
"""Inject one write into the block service and hard-exit mid-transaction.

The process calls RaidStorage.write() directly against the same data
directory the service uses; the RAID4_CRASH_POINT hook inside the engine
makes the process disappear via os._exit (no cleanup, no atexit) at a
deterministic point, reproducing power loss.

Usage:
  python tools/crash-inject.py --point before_commit --offset 0 --data TENTATIVE
  python tools/crash-inject.py --point after_commit  --offset 0 --data DURABLE
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.storage import (  # noqa: E402
    CRASH_AFTER_COMMIT,
    CRASH_BEFORE_COMMIT,
    RaidStorage,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--point", choices=[CRASH_BEFORE_COMMIT, CRASH_AFTER_COMMIT],
        required=True,
    )
    parser.add_argument("--offset", type=int, required=True)
    parser.add_argument("--data", required=True, help="text payload to write")
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args()

    import os
    os.environ["RAID4_CRASH_POINT"] = args.point
    storage = RaidStorage(data_dir=args.data_dir)
    print(
        f"injecting write offset={args.offset} len={len(args.data)} "
        f"crash_point={args.point}",
        flush=True,
    )
    storage.write(args.offset, args.data.encode("utf-8"))
    print("ERROR: write returned without crashing", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
