#!/usr/bin/env python3
"""Rebuild one missing disk image from the two surviving disks via XOR.

The service itself only needs any two disks to read; this helper is used by
the demo to restore full redundancy after a failure, without the running
service. It refuses to overwrite an existing image.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("disk", choices=list(config.ALL_DISKS))
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args()

    data_dir = args.data_dir or config.DATA_DIR
    target = os.path.join(data_dir, config.DISK_FILES[args.disk])
    if os.path.exists(target):
        print(f"refusing: {target} already exists", file=sys.stderr)
        return 1

    survivors = [d for d in config.ALL_DISKS if d != args.disk]
    paths = [os.path.join(data_dir, config.DISK_FILES[d]) for d in survivors]
    for path in paths:
        if not os.path.exists(path):
            print(f"refusing: survivor disk missing: {path}", file=sys.stderr)
            return 1

    with open(paths[0], "rb") as a, open(paths[1], "rb") as b, open(target, "wb") as out:
        while True:
            chunk_a = a.read(1024 * 1024)
            chunk_b = b.read(1024 * 1024)
            if not chunk_a and not chunk_b:
                break
            if len(chunk_a) != len(chunk_b):
                print("survivor images have different sizes", file=sys.stderr)
                os.remove(target)
                return 1
            out.write(bytes(x ^ y for x, y in zip(chunk_a, chunk_b)))
        out.flush()
        os.fsync(out.fileno())
    print(f"rebuilt {args.disk} -> {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
