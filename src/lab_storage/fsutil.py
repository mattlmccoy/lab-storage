"""Filesystem helpers used by every lab-storage operation.

exFAT lessons (FLIR, Vention, and a real exFAT image measured 2026-09-23):
- macOS creates AppleDouble "._<name>" sidecars on exFAT/FAT even for plain open/write,
  because it attaches com.apple.provenance to files a process creates. They are ignored
  everywhere (is_junk) and counted in space estimates (space_needed).
- shutil.rmtree on exFAT intermittently fails with ENOENT when sidecars vanish mid-walk.
- F_FULLFSYNC fsyncs ONE file and then flushes the drive cache; other files must be fsynced
  first (flush_paths).
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

JUNK_NAMES = frozenset({".DS_Store", ".Spotlight-V100", ".Trashes", ".fseventsd",
                        "System Volume Information", "$RECYCLE.BIN",
                        ".lab-storage-journal"})  # lab-storage's own resume journal
JUNK_NAMES_ANY_CASE = frozenset({"thumbs.db", "desktop.ini"})     # Windows Explorer
APPLEDOUBLE_FS = frozenset({"exfat", "msdos", "vfat", "fat", "fat16", "fat32"})
PARTIAL_SUFFIX = ".partial"   # a dataset directory still being written
PART_SUFFIX = ".part"         # a single file still being written
DELETING_SUFFIX = ".lab-storage-deleting"   # a moved dataset's source, being removed


def is_junk(name: str) -> bool:
    """OS metadata never copied, hashed or listed. Takes ONE path component, not a path.
    zarr's .zarray/.zattrs/.zgroup are real data and are kept."""
    return (name.startswith("._") or name in JUNK_NAMES
            or name.casefold() in JUNK_NAMES_ANY_CASE)


def is_staging(name: str) -> bool:
    return name.endswith((PARTIAL_SUFFIX, PART_SUFFIX, DELETING_SUFFIX))


def listable(name: str) -> bool:
    """A directory entry that may appear in a dataset LISTING. Never use this as the copy or
    hash filter: a real data file named "foo.part" would be skipped and then deleted with the
    source. Copying and hashing use is_junk only."""
    return not (is_junk(name) or is_staging(name))


def on_disk_bytes(size: int, alloc_unit: int) -> int:
    """Space a file of `size` bytes occupies on a volume with this allocation unit."""
    if alloc_unit <= 0:
        raise ValueError(f"allocation unit must be positive, got {alloc_unit}")
    if size <= 0:
        return 0
    return -(-size // alloc_unit) * alloc_unit


def space_needed(sizes: Iterable[int], n_dirs: int, alloc_unit: int, *,
                 appledouble: bool, margin: float = 1.05) -> int:
    """Bytes a dataset needs on the destination: every file rounded up to the allocation unit,
    one unit per directory, and -- on exFAT/FAT under macOS (appledouble=True) -- one more unit
    per file and per directory for its ._ sidecar. Times a safety margin."""
    sizes = list(sizes)
    units = n_dirs + ((len(sizes) + n_dirs) if appledouble else 0)
    return int((sum(on_disk_bytes(s, alloc_unit) for s in sizes) + units * alloc_unit) * margin)


def _full_fsync_fd(fd: int) -> bool:
    """fsync, and on macOS force the drive cache to stable storage. True if F_FULLFSYNC ran."""
    if sys.platform == "darwin":
        import fcntl
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return True
        except OSError:
            pass
    os.fsync(fd)
    return False


def sync_dir(path: Path) -> None:
    """Persist a directory's entries (renames, creations) where the platform allows it."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:                  # e.g. Windows cannot open directories
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _open_for_sync(path: Path) -> int:
    """A descriptor fsync accepts: Windows needs a writable handle for files; directories
    (POSIX only) are opened read-only."""
    if os.name == "nt" and path.is_file():
        return os.open(path, os.O_RDWR)
    return os.open(path, os.O_RDONLY)


def flush_paths(paths: Iterable[Path]) -> bool:
    """Make `paths` durable: sync every directory's entries, fsync every file, then force the
    device cache to stable storage once via the LAST path (file or directory).
    Returns True when the strong flush (macOS F_FULLFSYNC) ran; False means only fsync/os.sync
    happened. Raises FileNotFoundError for a missing path (never silently skipped)."""
    paths = [Path(p) for p in paths]
    if not paths:
        return False
    for p in paths:
        if not p.exists():
            raise FileNotFoundError(errno.ENOENT, "cannot flush a missing path", str(p))
    for p in paths:
        if p.is_dir():
            sync_dir(p)
        else:
            fd = _open_for_sync(p)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    strong = False
    try:
        fd = _open_for_sync(paths[-1])
    except OSError:                         # e.g. Windows cannot open a directory
        fd = None
    if fd is not None:
        try:
            strong = _full_fsync_fd(fd)
        except OSError:
            strong = False
        finally:
            os.close(fd)
    if not strong and hasattr(os, "sync"):
        os.sync()
    return strong


def atomic_write_json(path: Path, data: Any, *, durable: bool = False) -> None:
    """Write JSON (UTF-8) via a temp file in the same directory + os.replace. Keeps an existing
    file's permission bits (new files 0644). The temp file carries the staging suffix so a crash
    leftover is never listed. durable=True also forces the device flush and syncs the directory
    (use it for the shared drive marker)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=PART_SUFFIX, dir=path.parent)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True, ensure_ascii=False)
            f.flush()
            if durable:
                _full_fsync_fd(f.fileno())
            else:
                os.fsync(f.fileno())
        os.replace(tmp, path)
        if durable:
            flush_paths([path, path.parent])   # the rename reaches the drive, not just its cache
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _rmtree_tolerant(path: Path) -> None:
    """shutil.rmtree that skips entries already gone (exFAT drops ._<name> together with <name>)
    instead of aborting the walk; every other error propagates."""
    def handler(func, p, exc):
        err = exc if isinstance(exc, BaseException) else exc[1]
        if isinstance(err, FileNotFoundError):
            return
        raise err
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=handler)
    else:
        shutil.rmtree(path, onerror=handler)


def remove_tree(path: Path, retries: int = 5, *, missing_ok: bool = True) -> None:
    """Delete a directory tree, skipping entries that vanish mid-walk (exFAT drops ._<name> with
    <name>), then remove the sibling
    "._<name>" AppleDouble file. Refuses mount points and empty/"."/".." names. A missing path
    is a no-op (missing_ok) and then leaves any stray sibling alone."""
    path = Path(path)
    if path.name in ("", ".", "..") or os.path.ismount(path):
        raise ValueError(f"refusing to remove {path}: not a dataset directory")
    if not path.exists():
        if missing_ok:
            return
        raise FileNotFoundError(errno.ENOENT, "no such directory", str(path))
    last: OSError | None = None
    for attempt in range(retries):
        try:
            _rmtree_tolerant(path)
            break
        except FileNotFoundError as e:
            last = e
            if not path.exists():
                break
        except OSError as e:
            last = e
            if e.errno not in (errno.ENOENT, errno.ENOTEMPTY) or attempt == retries - 1:
                raise
        time.sleep(0.05 * (attempt + 1))
    if path.exists():
        raise OSError(errno.ENOTEMPTY, f"could not remove {path}") from last
    try:
        path.with_name("._" + path.name).unlink()
    except FileNotFoundError:
        pass


def casefold_collision(parent: Path, name: str) -> str | None:
    """On exFAT/NTFS two names differing only in case are the same entry. Return an existing
    entry that equals `name` case-insensitively but is spelled differently, else None.
    (casefold is slightly broader than exFAT's upcase table, e.g. ß/SS: errs toward refusing.)"""
    try:
        entries = os.listdir(parent)
    except FileNotFoundError:
        return None
    folded = name.casefold()
    for e in entries:
        if e != name and e.casefold() == folded:
            return e
    return None


def is_read_only(path: Path) -> bool:
    """True when the volume holding `path` is mounted read-only. Raises FileNotFoundError for a
    missing path. Where statvfs is unavailable (Windows) this falls back to os.access, which
    reports the user's write permission, not the mount flag (errs toward "read-only")."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(errno.ENOENT, "no such path", str(path))
    try:
        return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
    except (AttributeError, OSError):
        return not os.access(path, os.W_OK)
