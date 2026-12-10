"""File walking and hashing. Junk (AppleDouble, .DS_Store, ...) never contributes to a hash,
so a run on the drive with leftover ._* sidecars hashes the same as its local twin."""
from __future__ import annotations

import fnmatch
import hashlib
import os
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .fsutil import is_junk

# Windows opens os.open() descriptors in TEXT mode unless O_BINARY is set: reads stop at 0x1A and
# writes turn LF into CRLF, so a copy differed from its source and its hash check failed. 0 elsewhere.
O_BINARY = getattr(os, "O_BINARY", 0)

CHUNK = 4 * 1024 * 1024
F_NOCACHE = 48            # macOS <sys/fcntl.h>


class SymlinkInDataset(ValueError):
    """The dataset contains symlinks. exFAT cannot store them and a copy would silently change
    what they point to, so datasets with symlinks are refused rather than moved."""

    def __init__(self, root: Path, paths: list[str]):
        self.root, self.paths = Path(root), paths
        super().__init__(f"{root} contains symlinks: {', '.join(paths)}")


def nfc(rel: str) -> str:
    """The canonical (NFC) form of a relative path. exFAT lists names decomposed (NFD) and APFS
    keeps them as created, so hashes and keys use NFC while files are opened by on-disk name."""
    return unicodedata.normalize("NFC", rel)


def iter_files(root: Path) -> list[str]:
    """Sorted POSIX-style relative paths (on-disk names) of every real file under root; junk is
    skipped. Raises SymlinkInDataset if any file or folder is a symlink (dangling ones too)."""
    root = Path(root)
    out, links = [], []
    for dirpath, dirnames, filenames in os.walk(root):
        keep = []
        for d in dirnames:
            if is_junk(d):
                continue
            if os.path.islink(os.path.join(dirpath, d)):
                links.append(Path(dirpath, d).relative_to(root).as_posix())
            else:
                keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            if is_junk(f):
                continue
            rel = Path(dirpath, f).relative_to(root).as_posix()
            if os.path.islink(os.path.join(dirpath, f)):
                links.append(rel)
            else:
                out.append(rel)
    if links:
        raise SymlinkInDataset(root, sorted(links))
    return sorted(out)


def _open_nocache(path: Path) -> tuple[int, bool]:
    fd = os.open(path, os.O_RDONLY | O_BINARY)
    try:
        if sys.platform == "darwin":
            import fcntl
            fcntl.fcntl(fd, F_NOCACHE, 1)
            return fd, True
        if hasattr(os, "posix_fadvise"):
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            return fd, True
    except OSError:
        pass
    return fd, False


_MS_INVALIDATE = 0x0002      # macOS <sys/mman.h>
_PROT_READ, _MAP_SHARED = 0x01, 0x0001


def evict(path: Path) -> bool:
    """Drop the OS page cache for `path`, so the next no-cache read comes from the device.
    macOS: mmap + msync(MS_INVALIDATE) + munmap (F_NOCACHE alone does not evict pages already
    cached -- measured). Linux: posix_fadvise(DONTNEED) (clean pages only; flush first).
    Returns True when an eviction ran, False where the platform offers none (Windows)."""
    size = os.path.getsize(path)
    if sys.platform == "darwin":
        if size == 0:
            return True
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        libc.mmap.restype = ctypes.c_void_p
        libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int64]
        libc.msync.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
        libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        fd = os.open(path, os.O_RDONLY | O_BINARY)
        try:
            addr = libc.mmap(None, size, _PROT_READ, _MAP_SHARED, fd, 0)
            if addr is None or addr == ctypes.c_void_p(-1).value:
                raise OSError(ctypes.get_errno(), f"mmap failed for {path}")
            try:
                if libc.msync(addr, size, _MS_INVALIDATE) != 0:
                    raise OSError(ctypes.get_errno(), f"msync(MS_INVALIDATE) failed for {path}")
            finally:
                libc.munmap(addr, size)
        finally:
            os.close(fd)
        return True
    if hasattr(os, "posix_fadvise"):
        fd = os.open(path, os.O_RDONLY | O_BINARY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
        return True
    return False


def _hash_path(path: Path, nocache: bool) -> tuple[str, bool, int]:
    h = hashlib.sha256()
    if nocache:
        evict(Path(path))                  # F_NOCACHE alone does not drop cached pages
        fd, bypassed = _open_nocache(Path(path))
    else:
        fd, bypassed = os.open(path, os.O_RDONLY | O_BINARY), False
    n = 0
    try:
        while True:
            b = os.read(fd, CHUNK)
            if not b:
                break
            h.update(b)
            n += len(b)
    finally:
        os.close(fd)
    return h.hexdigest(), bypassed, n


def hash_file(path: Path, *, nocache: bool = False) -> tuple[str, bool]:
    """(sha256 hex, bypassed). `bypassed` means no-cache mode was SET on this read (macOS
    F_NOCACHE, Linux POSIX_FADV_DONTNEED). It is NOT proof the bytes came from the device: on
    macOS F_NOCACHE does not evict pages already cached, so a verify reads the device only if
    the file was also WRITTEN without caching (transfer.copy_tree does this)."""
    digest, bypassed, _n = _hash_path(path, nocache)
    return digest, bypassed


@dataclass(frozen=True)
class TreeHash:
    hexdigest: str
    n_files: int
    size_bytes: int
    files: dict = field(repr=False, compare=False)     # NFC rel -> (size, sha256)
    bypassed: bool = field(default=False, compare=False)

    @classmethod
    def from_files(cls, files: dict, *, bypassed: bool = False) -> "TreeHash":
        """Build the tree digest from already-verified per-file (size, sha256) entries keyed by
        NFC relative path -- identical to tree_hash() over the same content."""
        agg = hashlib.sha256()
        total = 0
        for rel in sorted(files):
            size, digest = files[rel]
            total += size
            agg.update(f"{rel}\0{size}\0{digest}\n".encode("utf-8"))
        return cls(agg.hexdigest(), len(files), total, dict(files), bypassed)


def tree_hash(root: Path, *, nocache: bool = False) -> TreeHash:
    root = Path(root)
    files: dict = {}
    all_bypassed = True
    for rel in iter_files(root):
        key = nfc(rel)
        if key in files:
            raise ValueError(f"{root}: two names normalize to {key!r}")
        digest, bypassed, size = _hash_path(root / rel, nocache)
        all_bypassed = all_bypassed and bypassed
        files[key] = (size, digest)
    return TreeHash.from_files(files, bypassed=bool(files) and all_bypassed)


@dataclass(frozen=True)
class Diff:
    only_a: list
    only_b: list
    differ: list

    identical: bool = False
    sidecar_only: bool = False


def diff_trees(a: TreeHash, b: TreeHash, *, mutable_paths: tuple = ()) -> Diff:
    ka, kb = set(a.files), set(b.files)
    only_a, only_b = sorted(ka - kb), sorted(kb - ka)
    differ = sorted(k for k in ka & kb if a.files[k] != b.files[k])
    identical = not (only_a or only_b or differ)
    mutable = lambda rel: any(fnmatch.fnmatch(rel, pat) for pat in mutable_paths)  # noqa: E731
    changed = only_a + only_b + differ
    sidecar_only = (not identical and bool(mutable_paths)
                    and all(mutable(r) for r in changed))
    return Diff(only_a, only_b, differ, identical=identical, sidecar_only=sidecar_only)
