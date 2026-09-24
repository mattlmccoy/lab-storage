"""Filesystem helpers used by every lab-storage operation.

exFAT lessons from the FLIR and Vention tools: macOS writes AppleDouble "._<name>" sidecars
next to anything copied with xattrs, and shutil.rmtree on exFAT intermittently fails with
ENOENT when those sidecars vanish mid-walk.
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

JUNK_NAMES = frozenset({".DS_Store", ".Spotlight-V100", ".Trashes", ".fseventsd",
                        "System Volume Information", "$RECYCLE.BIN"})
PARTIAL_SUFFIX = ".partial"   # a dataset directory still being written
PART_SUFFIX = ".part"         # a single file still being written


def is_junk(name: str) -> bool:
    """OS metadata that is never copied, hashed or listed. zarr's .zarray/.zattrs/.zgroup
    are real data and are kept."""
    return name.startswith("._") or name in JUNK_NAMES


def is_staging(name: str) -> bool:
    return name.endswith(PARTIAL_SUFFIX) or name.endswith(PART_SUFFIX)


def listable(name: str) -> bool:
    """A directory entry that may appear in a dataset listing."""
    return not (is_junk(name) or is_staging(name))


def on_disk_bytes(size: int, alloc_unit: int) -> int:
    """Space a file of `size` bytes occupies on a volume with this allocation unit."""
    if size <= 0:
        return 0
    return -(-size // alloc_unit) * alloc_unit


def atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON (UTF-8) via a temp file in the same directory + os.replace. Plain file I/O,
    so no extended attributes and no AppleDouble sidecar on exFAT."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def remove_tree(path: Path, retries: int = 5) -> None:
    """Delete a directory tree, tolerating exFAT ENOENT races, then remove the sibling
    "._<name>" AppleDouble file macOS may have left next to it."""
    path = Path(path)
    for attempt in range(retries):
        try:
            shutil.rmtree(path)
            break
        except FileNotFoundError:
            if not path.exists():
                break
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTEMPTY) or attempt == retries - 1:
                raise
        time.sleep(0.05 * (attempt + 1))
    if path.exists():
        raise OSError(errno.ENOTEMPTY, f"could not remove {path}")
    try:
        path.with_name("._" + path.name).unlink()
    except FileNotFoundError:
        pass


def casefold_collision(parent: Path, name: str) -> str | None:
    """On exFAT/NTFS two names differing only in case are the same entry. Return an existing
    entry that equals `name` case-insensitively but is spelled differently, else None."""
    try:
        entries = os.listdir(parent)
    except FileNotFoundError:
        return None
    folded = name.casefold()
    for e in entries:
        if e != name and e.casefold() == folded:
            return e
    return None


def full_sync(file_path: Path) -> None:
    """Flush the device holding `file_path` (any FILE on that volume) to stable storage.
    macOS: one F_FULLFSYNC asks the drive to flush its whole write cache, so a single call per
    dataset suffices. Elsewhere, or if the call is refused: fsync the file, then os.sync()."""
    fd = os.open(file_path, os.O_RDONLY)
    try:
        if sys.platform == "darwin":
            import fcntl
            try:
                fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
                return
            except OSError:
                pass
        os.fsync(fd)
    finally:
        os.close(fd)
    if hasattr(os, "sync"):
        os.sync()


def is_read_only(path: Path) -> bool:
    """True when the volume holding `path` is mounted read-only."""
    try:
        return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
    except (AttributeError, OSError):        # Windows has no statvfs
        return not os.access(path, os.W_OK)
