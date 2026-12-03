"""Concurrency + crash regression worker.

Floods several stripes with overwrite transactions. When the process-wide
RAID4_CRASH_POINT fires (inside the engine), the process hard-exits via
os._exit, leaving whatever per-transaction journal files were in flight.

Environment:
  RAID4_DATA_DIR, RAID4_STRIPE_SIZE, RAID4_NUM_STRIPES, RAID4_CRASH_POINT
  CRASH_STRIPES   comma-separated stripe indices to write
"""
import os
import sys
import threading

sys.path.insert(0, os.environ["WORKSPACE_DIR"])

from app.storage import RaidStorage  # noqa: E402

storage = RaidStorage(data_dir=os.environ["RAID4_DATA_DIR"])
stripes = [int(x) for x in os.environ["CRASH_STRIPES"].split(",")]
barrier = threading.Barrier(len(stripes))


def flood(stripe: int) -> None:
    offset = stripe * 2 * storage.stripe_size  # data0 slice of this stripe
    barrier.wait()
    for i in range(1000):
        storage.write(offset, bytes([(i + stripe) & 0xFF]) * 64)


threads = [threading.Thread(target=flood, args=(st,)) for st in stripes]
for t in threads:
    t.start()
for t in threads:
    t.join()
print("flood completed without crashing (unexpected with a crash point)")
