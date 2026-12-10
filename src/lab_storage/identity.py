"""Stable drive identity: one marker file per drive, shared by every tool.

Rules (FLIR + Vention reviews, 2026-09-23):
- a drive with tool folders but no marker is LEGACY: visible, keyed by volume UUID or label;
- identify() never writes; the marker is written only by ensure_marker(), called from a write
  operation (register / move / copy), never on a read-only mount;
- concurrent updaters take an OS advisory lock (flock / msvcrt) on `.lab-storage.lock`, which is
  never deleted; they re-read, merge their own `tools` entry, write, and re-read to confirm (no
  lost updates);
- a marker that exists but does not parse is refused, never replaced (a new drive_id would
  orphan every tool's catalog entries);
- a marker whose volume_uuid disagrees with the mounted volume is flagged (cloned drive).
"""
from __future__ import annotations

import datetime as _dt
import errno
import json
import os
import plistlib
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import fsutil

MARKER_NAME = ".lab-storage.json"
LOCK_NAME = ".lab-storage.lock"
SCHEMA = 1


class MarkerError(RuntimeError):
    """The marker cannot be read or written safely; nothing was changed."""


@dataclass(frozen=True)
class DriveIdentity:
    key: str                  # drive_id, or "uuid:<volume uuid>" / "label:<label>" when legacy
    drive_id: str | None
    volume_uuid: str | None
    label: str
    legacy: bool
    clone_suspect: bool = False


def volume_uuid(mount: str | os.PathLike, run=subprocess.run) -> str | None:
    """macOS volume UUID via diskutil; None elsewhere or on ANY failure (never raises)."""
    if sys.platform != "darwin":
        return None
    try:
        out = run(["diskutil", "info", "-plist", str(mount)], capture_output=True, timeout=10,
                  check=True).stdout
        info = plistlib.loads(out)
    except Exception:                        # noqa: BLE001 -- ExpatError, InvalidFileException,
        return None                          # timeouts, a missing diskutil: all mean "unknown"
    value = info.get("VolumeUUID") if isinstance(info, dict) else None
    return value if isinstance(value, str) and value else None


def read_marker(mount: str | os.PathLike) -> dict | None:
    """The parsed marker, None if absent. Anything else unreadable or malformed raises
    MarkerError and is never replaced. A UTF-8 byte-order mark (PowerShell 5) is accepted."""
    p = Path(mount) / MARKER_NAME
    try:
        raw = p.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise MarkerError(f"{p} cannot be read ({e}); refusing to replace it") from e
    try:
        m = json.loads(raw)
    except json.JSONDecodeError as e:
        raise MarkerError(f"{p} exists but is not valid JSON ({e}); refusing to replace it") from e
    if not (isinstance(m, dict) and m.get("schema") == SCHEMA and isinstance(m.get("drive_id"), str)
            and isinstance(m.get("tools"), dict)):
        raise MarkerError(f"{p} has an unexpected shape; refusing to replace it")
    try:
        uuid.UUID(m["drive_id"])
    except ValueError as e:
        raise MarkerError(f"{p} has an invalid drive_id {m['drive_id']!r}; refusing to replace it") from e
    return m


def identify(mount: str | os.PathLike, label: str, *,
             uuid_fn: Callable[[str], str | None] = volume_uuid) -> DriveIdentity:
    live_uuid = uuid_fn(str(mount))
    m = read_marker(mount)
    if m is None:
        key = f"uuid:{live_uuid}" if live_uuid else f"label:{label}"
        return DriveIdentity(key, None, live_uuid, label, legacy=True)
    rec = m.get("volume_uuid")
    clone = bool(rec and live_uuid and rec != live_uuid)
    return DriveIdentity(m["drive_id"], m["drive_id"], live_uuid, label, legacy=False,
                         clone_suspect=clone)


def _try_lock(fd: int) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as e:
        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK):
            return False
        raise MarkerError(f"cannot lock the marker ({e})") from e


def _unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _locked(lock: Path, timeout: float):
    """Exclusive OS advisory lock on `lock`. The file is NEVER deleted: unlinking a locked file
    lets a second writer lock a fresh inode. A crashed holder or a yanked drive releases the
    lock with the process or mount, so no staleness heuristic is needed."""
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o644)
    try:
        deadline = time.monotonic() + timeout
        while not _try_lock(fd):
            if time.monotonic() > deadline:
                raise MarkerError(f"timed out after {timeout}s waiting for {lock} "
                                  "(another tool is updating the marker)")
            time.sleep(0.02)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        try:
            os.close(fd)
        except OSError:                  # drive yanked: keep the original error visible
            pass


def ensure_marker(mount: str | os.PathLike, tool: str, folder: str, *, label: str,
                  uuid_fn: Callable[[str], str | None] = volume_uuid,
                  timeout: float = 10.0) -> dict:
    """Create the marker (adopting existing folders untouched) or add this tool's entry."""
    mount = Path(mount)
    if fsutil.is_read_only(mount):
        raise MarkerError(f"{mount} is read-only; not writing a marker")
    with _locked(mount / LOCK_NAME, timeout):
        m = read_marker(mount)
        if m is None:
            m = {"schema": SCHEMA, "drive_id": str(uuid.uuid4()),
                 "created_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                 "label_at_creation": label, "volume_uuid": uuid_fn(str(mount)), "tools": {}}
        elif not m.get("volume_uuid"):
            m["volume_uuid"] = uuid_fn(str(mount))      # created on Windows / diskutil failed
        before = set(m["tools"])
        m["tools"][tool] = {"folder": folder}
        fsutil.atomic_write_json(mount / MARKER_NAME, m, durable=True)
        confirmed = read_marker(mount)
        if (confirmed is None or confirmed["drive_id"] != m["drive_id"]
                or confirmed["tools"].get(tool) != {"folder": folder}
                or not before <= set(confirmed["tools"])):
            raise MarkerError("marker write was not confirmed on re-read")
        return confirmed
