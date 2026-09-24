"""Stable drive identity: one marker file per drive, shared by every tool.

Rules (FLIR + Vention reviews, 2026-09-23):
- a drive with tool folders but no marker is LEGACY: visible, keyed by volume UUID or label;
- identify() never writes; the marker is written only by ensure_marker(), called from a write
  operation (register / move / copy), never on a read-only mount;
- concurrent updaters take an O_EXCL lock, re-read, merge their own `tools` entry, write, and
  re-read to confirm (no lost updates);
- a marker that exists but does not parse is refused, never replaced (a new drive_id would
  orphan every tool's catalog entries);
- a marker whose volume_uuid disagrees with the mounted volume is flagged (cloned drive).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import plistlib
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import fsutil

MARKER_NAME = ".lab-storage.json"
LOCK_NAME = ".lab-storage.lock"
SCHEMA = 1
STALE_LOCK_S = 60.0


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
    """macOS volume UUID via diskutil; None elsewhere or on any failure."""
    if sys.platform != "darwin":
        return None
    try:
        out = run(["diskutil", "info", "-plist", str(mount)], capture_output=True, timeout=10,
                  check=True).stdout
        return plistlib.loads(out).get("VolumeUUID")
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ValueError):
        return None


def read_marker(mount: str | os.PathLike) -> dict | None:
    p = Path(mount) / MARKER_NAME
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        m = json.loads(raw)
    except json.JSONDecodeError as e:
        raise MarkerError(f"{p} exists but is not valid JSON ({e}); refusing to replace it") from e
    if not (isinstance(m, dict) and m.get("schema") == SCHEMA and isinstance(m.get("drive_id"), str)
            and isinstance(m.get("tools"), dict)):
        raise MarkerError(f"{p} has an unexpected shape; refusing to replace it")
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


def _acquire(lock: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > STALE_LOCK_S:
                    lock.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() > deadline:
                raise MarkerError(f"timed out waiting for {lock}")
            time.sleep(0.02)


def ensure_marker(mount: str | os.PathLike, tool: str, folder: str, *, label: str,
                  uuid_fn: Callable[[str], str | None] = volume_uuid,
                  timeout: float = 10.0) -> dict:
    """Create the marker (adopting existing folders untouched) or add this tool's entry."""
    mount = Path(mount)
    if fsutil.is_read_only(mount):
        raise MarkerError(f"{mount} is read-only; not writing a marker")
    lock = mount / LOCK_NAME
    _acquire(lock, timeout)
    try:
        m = read_marker(mount)
        if m is None:
            m = {"schema": SCHEMA, "drive_id": str(uuid.uuid4()),
                 "created_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                 "label_at_creation": label, "volume_uuid": uuid_fn(str(mount)), "tools": {}}
        m["tools"][tool] = {"folder": folder}
        fsutil.atomic_write_json(mount / MARKER_NAME, m, durable=True)
        confirmed = read_marker(mount)
        if confirmed is None or confirmed["tools"].get(tool) != {"folder": folder}:
            raise MarkerError("marker write was not confirmed on re-read")
        return confirmed
    finally:
        try:
            lock.unlink()
        except FileNotFoundError:
            pass
