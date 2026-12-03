"""Subprocess worker: performs exactly one write and hard-exits per crash point.

Used to simulate power loss (SIGKILL semantics via os._exit) at deterministic
points inside the storage transaction. Configuration via environment:

  RAID4_DATA_DIR      data directory
  RAID4_CRASH_POINT   before_commit | after_commit | ""
  CRASH_OFFSET        logical write offset
  CRASH_PAYLOAD       text payload
  RAID4_STRIPE_SIZE   optional stripe size override
"""
import os
import sys

# Runtime path insertion works even under "python -I".
sys.path.insert(0, os.environ["WORKSPACE_DIR"])

from app.storage import RaidStorage  # noqa: E402

storage = RaidStorage(data_dir=os.environ["RAID4_DATA_DIR"])
storage.write(
    int(os.environ["CRASH_OFFSET"]),
    os.environ["CRASH_PAYLOAD"].encode("utf-8"),
)
print("write returned (unexpected with a crash point)")
