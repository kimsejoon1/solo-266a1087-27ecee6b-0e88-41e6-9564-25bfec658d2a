"""RAID4-style storage engine.

Layout: two data disks (data0, data1) and one parity disk, each backed by a
local file. Every data disk holds ``NUM_STRIPES`` slices of ``STRIPE_SIZE``
bytes; logical slice ``s`` maps to stripe ``s // 2`` on data disk ``s % 2``.

Durability model (write-ahead journal)
--------------------------------------
Each overwrite is one transaction and gets its own journal file
``journal-<txn>.log`` so transactions on different stripes never share a log:

1. BEGIN + full new data slice + full new parity stripe + COMMIT are appended
   to the transaction's journal and fsynced. The journal stores *absolute*
   slice images, so redo is idempotent.
2. The data slice and parity stripe are written to the image files and fsynced.
3. END is appended; the journal file is deleted.

Crash rules:

* no COMMIT record found  -> the whole write is rolled back (image files were
  never touched before COMMIT);
* COMMIT without END       -> the whole write is redone, including when one
  disk is missing (writes to absent disks are skipped, the XOR identity still
  holds for every surviving pair);
* torn / truncated tail    -> parsing stops at the first bad record, which can
  only belong to an uncommitted transaction, so it is rolled back.

On startup every ``journal-*.log`` file is scanned; committed transactions are
redone in transaction-id order and every journal file is then removed. A
legacy single-file ``journal.log`` is accepted by the same parser.
"""
from __future__ import annotations

import glob
import os
import struct
import threading
from dataclasses import dataclass

from . import config

MAGIC = b"WAL1"
# Standard layout (">") has no padding: the header is exactly 27 bytes.
HEADER = struct.Struct(">4sBQIBBII")
HEADER_SIZE = HEADER.size

REC_BEGIN = 1
REC_DATA = 2
REC_PARITY = 3
REC_COMMIT = 4
REC_END = 5

# Test hooks: hard-exit the process at a specific point, simulating power loss
# (no cleanup, no atexit). Controlled by RAID4_CRASH_POINT.
CRASH_BEFORE_COMMIT = "before_commit"
CRASH_AFTER_COMMIT = "after_commit"


class StorageError(Exception):
    """Base class for storage failures."""


class SliceBoundaryError(StorageError):
    """A write is empty, out of range or straddles a slice boundary."""


class DegradedWriteError(StorageError):
    """Raised when a write is attempted without all three disks present."""


class InsufficientDisksError(StorageError):
    """Raised when a read cannot be served with the surviving disks."""


@dataclass
class TxnRecord:
    txn: int
    stripe: int
    disk: int
    offset: int
    length: int
    data: bytes | None = None
    parity: bytes | None = None
    committed: bool = False
    ended: bool = False


def xor_bytes(a: bytes, b: bytes) -> bytes:
    if len(a) != len(b):
        raise StorageError("xor operands have different lengths")
    return bytes(x ^ y for x, y in zip(a, b))


def _fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        # Best effort: some filesystems do not support fsync on directories.
        pass


class RaidStorage:
    """Thread-safe RAID4 storage over three image files plus a WAL journal."""

    def __init__(self, data_dir: str | None = None) -> None:
        self.data_dir = data_dir or config.DATA_DIR
        self.stripe_size = config.STRIPE_SIZE
        self.num_stripes = config.NUM_STRIPES
        self.capacity = self.num_stripes * self.stripe_size * 2
        self.crash_point = os.environ.get("RAID4_CRASH_POINT", "")

        os.makedirs(self.data_dir, exist_ok=True)
        self._paths = {
            name: os.path.join(self.data_dir, fname)
            for name, fname in config.DISK_FILES.items()
        }

        self._fds: dict[str, int] = {}
        self.present: set[str] = set()
        self._stripe_locks = [
            threading.Lock() for _ in range(self.num_stripes)
        ]
        self._txn_lock = threading.Lock()
        self._next_txn = 1

        self._open_disks()
        self._recover()

    # ------------------------------------------------------------------ open
    def _open_disks(self) -> None:
        fresh_deploy = not any(
            os.path.exists(p) for p in self._paths.values()
        )
        for name, path in self._paths.items():
            if os.path.exists(path):
                fd = os.open(path, os.O_RDWR)
                self._fds[name] = fd
                self.present.add(name)
            elif fresh_deploy:
                # First boot: create all three zeroed (sparse) image files.
                fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
                os.ftruncate(fd, self.num_stripes * self.stripe_size)
                os.fsync(fd)
                self._fds[name] = fd
                self.present.add(name)
        if fresh_deploy:
            _fsync_dir(self.data_dir)

    @property
    def writable(self) -> bool:
        return self.present == set(config.ALL_DISKS)

    def health(self) -> dict:
        return {
            "mode": "healthy" if self.writable else "degraded",
            "writable": self.writable,
            "present_disks": sorted(self.present),
            "missing_disks": sorted(set(config.ALL_DISKS) - self.present),
            "stripe_size": self.stripe_size,
            "num_stripes": self.num_stripes,
            "logical_capacity": self.capacity,
        }

    # ------------------------------------------------------------- journal IO
    def _pack(
        self,
        rtype: int,
        txn: int,
        stripe: int = 0,
        disk: int = 0,
        offset: int = 0,
        length: int = 0,
    ) -> bytes:
        header = HEADER.pack(
            MAGIC, rtype, txn, stripe, disk, 0, offset, length
        )
        return header

    def _journal_path(self, txn: int) -> str:
        return os.path.join(
            self.data_dir, f"{config.JOURNAL_PREFIX}{txn:020d}.log"
        )

    def _journal_append(self, path: str, blob: bytes) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        try:
            os.write(fd, blob)
            os.fsync(fd)
        finally:
            os.close(fd)

    def _parse_journal_file(self, path: str) -> dict[int, TxnRecord]:
        txns: dict[int, TxnRecord] = {}
        with open(path, "rb") as fh:
            blob = fh.read()
        pos = 0
        while pos + HEADER_SIZE <= len(blob):
            try:
                magic, rtype, txn, stripe, disk, _flags, offset, length = (
                    HEADER.unpack(blob[pos : pos + HEADER_SIZE])
                )
            except struct.error:
                break
            if magic != MAGIC:
                break
            body = b""
            if rtype in (REC_DATA, REC_PARITY) and length:
                end = pos + HEADER_SIZE + length
                if end > len(blob):
                    break  # torn payload: stop, transaction stays incomplete
                body = blob[pos + HEADER_SIZE : end]
            rec = txns.get(txn)
            if rec is None:
                if rtype != REC_BEGIN:
                    break  # never saw BEGIN for this txn: journal is corrupt
                rec = TxnRecord(
                    txn=txn, stripe=stripe, disk=disk, offset=offset,
                    length=length,
                )
                txns[txn] = rec
            if rtype == REC_DATA:
                rec.data = body
            elif rtype == REC_PARITY:
                rec.parity = body
            elif rtype == REC_COMMIT:
                rec.committed = True
            elif rtype == REC_END:
                rec.ended = True
            pos += HEADER_SIZE + len(body)
        return txns

    def _journal_files(self) -> list[str]:
        files = glob.glob(os.path.join(self.data_dir, config.JOURNAL_GLOB))
        legacy = os.path.join(self.data_dir, config.JOURNAL_FILE)
        if os.path.exists(legacy):
            files.append(legacy)
        return sorted(files)

    def _discard_journal(self, path: str) -> None:
        try:
            os.remove(path)
        except FileNotFoundError:
            return
        _fsync_dir(self.data_dir)

    # -------------------------------------------------------------- recovery
    def _recover(self) -> None:
        # Each transaction owns one journal file, so transactions on different
        # stripes can be in flight concurrently without ever sharing a log.
        all_txns: dict[int, tuple[TxnRecord, str]] = {}
        for path in self._journal_files():
            for txn, rec in self._parse_journal_file(path).items():
                all_txns[txn] = (rec, path)
        if not all_txns:
            for path in self._journal_files():
                self._discard_journal(path)
            return
        # Redo lower transaction ids first; per stripe the stripe lock makes
        # ids strictly ordered, so final images match the committed order.
        for txn in sorted(all_txns):
            rec, path = all_txns[txn]
            if rec.ended:
                # Fully applied and almost removed; nothing to redo.
                pass
            elif (
                rec.committed
                and rec.data is not None
                and rec.parity is not None
                and len(rec.data) == self.stripe_size
                and len(rec.parity) == self.stripe_size
            ):
                self._redo(rec)
            # else: uncommitted/torn transaction -> image files were never
            # modified before COMMIT, so removing the journal rolls it back.
            self._discard_journal(path)
        self._next_txn = max(all_txns) + 1

    def _redo(self, txn: TxnRecord) -> None:
        target = config.DATA0 if txn.disk == 0 else config.DATA1
        self._absolute_write(target, txn.stripe, txn.data)
        self._absolute_write(config.PARITY, txn.stripe, txn.parity)

    def _absolute_write(self, disk: str, stripe: int, blob: bytes) -> None:
        """Write a full slice image. No-op for a disk that is currently gone."""
        fd = self._fds.get(disk)
        if fd is None:
            return
        off = stripe * self.stripe_size
        view = memoryview(blob)
        written = 0
        while written < len(view):
            written += os.pwrite(fd, view[written:], off + written)
        os.fsync(fd)

    # ----------------------------------------------------------------- reads
    def _read_slice(self, disk: str, stripe: int) -> bytes:
        fd = self._fds.get(disk)
        if fd is not None:
            return os.pread(fd, self.stripe_size, stripe * self.stripe_size)
        # Reconstruct missing member from the other two: X = Y XOR P.
        others = [d for d in config.ALL_DISKS if d != disk]
        if any(d not in self._fds for d in others):
            raise InsufficientDisksError(
                f"disk {disk} is missing and not enough peers survive to "
                f"reconstruct stripe {stripe}"
            )
        chunks = [
            os.pread(
                self._fds[d], self.stripe_size, stripe * self.stripe_size
            )
            for d in others
        ]
        return xor_bytes(chunks[0], chunks[1])

    def read(self, offset: int, length: int) -> tuple[bytes, list[dict]]:
        if length <= 0:
            raise SliceBoundaryError("length must be positive")
        if offset < 0 or offset + length > self.capacity:
            raise SliceBoundaryError(
                f"range [{offset}, {offset + length}) exceeds capacity "
                f"{self.capacity}"
            )
        out = bytearray(length)
        sources: list[dict] = []
        remaining = length
        cursor = offset
        while remaining:
            slice_idx = cursor // self.stripe_size
            stripe = slice_idx // 2
            disk = config.DATA0 if slice_idx % 2 == 0 else config.DATA1
            in_off = cursor % self.stripe_size
            chunk_len = min(remaining, self.stripe_size - in_off)
            direct = disk in self._fds
            chunk = self._read_slice(disk, stripe)
            out[length - remaining : length - remaining + chunk_len] = (
                chunk[in_off : in_off + chunk_len]
            )
            sources.append(
                {
                    "slice": slice_idx,
                    "stripe": stripe,
                    "disk": disk,
                    "source": "direct" if direct else "reconstructed",
                }
            )
            cursor += chunk_len
            remaining -= chunk_len
        return bytes(out), sources

    def stripe_view(self, stripe: int) -> dict:
        if not 0 <= stripe < self.num_stripes:
            raise SliceBoundaryError(f"unknown stripe {stripe}")
        members = {}
        for disk in config.ALL_DISKS:
            direct = disk in self._fds
            members[disk] = {
                "available": True,
                "source": "direct" if direct else "reconstructed",
                "hex": self._read_slice(disk, stripe).hex(),
            }
        d0 = bytes.fromhex(members[config.DATA0]["hex"])
        d1 = bytes.fromhex(members[config.DATA1]["hex"])
        p = bytes.fromhex(members[config.PARITY]["hex"])
        return {
            "stripe": stripe,
            "members": members,
            "xor_consistent": xor_bytes(xor_bytes(d0, d1), p) == b"\x00" * len(p),
        }

    # ----------------------------------------------------------------- writes
    def _validate_write(self, offset: int, data: bytes) -> tuple[int, int, int]:
        length = len(data)
        if length == 0:
            raise SliceBoundaryError("empty writes are not allowed")
        if offset < 0 or offset + length > self.capacity:
            raise SliceBoundaryError(
                f"range [{offset}, {offset + length}) exceeds capacity "
                f"{self.capacity}"
            )
        slice_idx = offset // self.stripe_size
        if (offset % self.stripe_size) + length > self.stripe_size:
            raise SliceBoundaryError(
                f"write at offset {offset} length {length} straddles slice "
                f"{slice_idx}; each write must stay inside one data slice"
            )
        stripe = slice_idx // 2
        disk = slice_idx % 2
        return stripe, disk, offset % self.stripe_size

    def write(self, offset: int, data: bytes) -> dict:
        if not self.writable:
            raise DegradedWriteError(
                "all three disks must be present to accept a write; "
                f"missing: {sorted(set(config.ALL_DISKS) - self.present)}"
            )
        stripe, disk_idx, in_off = self._validate_write(offset, data)
        target = config.DATA0 if disk_idx == 0 else config.DATA1
        sibling = config.DATA1 if disk_idx == 0 else config.DATA0

        with self._stripe_locks[stripe]:
            with self._txn_lock:
                txn = self._next_txn
                self._next_txn += 1

            base = stripe * self.stripe_size
            old_data = os.pread(self._fds[target], self.stripe_size, base)
            sibling_data = os.pread(
                self._fds[sibling], self.stripe_size, base
            )
            new_data = bytearray(old_data)
            new_data[in_off : in_off + len(data)] = data
            new_data = bytes(new_data)
            new_parity = xor_bytes(new_data, sibling_data)

            jpath = self._journal_path(txn)
            begin = self._pack(
                REC_BEGIN, txn, stripe, disk_idx, in_off, len(data)
            )
            data_rec = self._pack(
                REC_DATA, txn, stripe, disk_idx, length=len(new_data)
            ) + new_data
            parity_rec = self._pack(
                REC_PARITY, txn, stripe, disk_idx,
                length=len(new_parity),
            ) + new_parity
            # Per-transaction journal file: no shared log, so transactions on
            # other stripes cannot have their records removed by this one.
            self._journal_append(jpath, begin + data_rec + parity_rec)

            if self.crash_point == CRASH_BEFORE_COMMIT:
                os._exit(77)

            self._journal_append(jpath, self._pack(REC_COMMIT, txn))

            if self.crash_point == CRASH_AFTER_COMMIT:
                os._exit(77)

            # COMMIT is durable: overwrite the two image files with
            # absolute slice images, then close the transaction.
            self._absolute_write(target, stripe, new_data)
            self._absolute_write(config.PARITY, stripe, new_parity)

            self._journal_append(jpath, self._pack(REC_END, txn))
            self._discard_journal(jpath)

        return {
            "txn": txn,
            "offset": offset,
            "length": len(data),
            "status": "committed",
            "stripe": stripe,
            "slice": stripe * 2 + disk_idx,
            "disk": target,
        }
