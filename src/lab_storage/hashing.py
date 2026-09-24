"""File walking and hashing. Junk (AppleDouble, .DS_Store, ...) never contributes to a hash,
so a run on the drive with leftover ._* sidecars hashes the same as its local twin."""
from __future__ import annotations

import fnmatch
import hashlib
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .fsutil import is_junk

CHUNK = 4 * 1024 * 1024
F_NOCACHE = 48            # macOS <sys/fcntl.h>


def iter_files(root: Path) -> list[str]:
    """Sorted POSIX-style relative paths of every real file under root (junk skipped)."""
    root = Path(root)
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not is_junk(d)]
        for f in filenames:
            if not is_junk(f):
                out.append(Path(dirpath, f).relative_to(root).as_posix())
    return sorted(out)


def _open_nocache(path: Path) -> tuple[int, bool]:
    fd = os.open(path, os.O_RDONLY)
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


def hash_file(path: Path, *, nocache: bool = False) -> tuple[str, bool]:
    """(sha256 hex, cache_bypassed). With nocache the read bypasses the OS page cache where the
    platform allows, so a verify reads the device, not memory."""
    h = hashlib.sha256()
    if nocache:
        fd, bypassed = _open_nocache(Path(path))
    else:
        fd, bypassed = os.open(path, os.O_RDONLY), False
    try:
        while True:
            b = os.read(fd, CHUNK)
            if not b:
                break
            h.update(b)
    finally:
        os.close(fd)
    return h.hexdigest(), bypassed


@dataclass(frozen=True)
class TreeHash:
    hexdigest: str
    n_files: int
    size_bytes: int
    files: dict = field(repr=False, compare=False)     # rel -> (size, sha256)


def tree_hash(root: Path, *, nocache: bool = False) -> TreeHash:
    root = Path(root)
    files = {}
    agg = hashlib.sha256()
    total = 0
    for rel in iter_files(root):
        p = root / rel
        size = p.stat().st_size
        digest, _ = hash_file(p, nocache=nocache)
        files[rel] = (size, digest)
        total += size
        agg.update(f"{rel}\0{size}\0{digest}\n".encode("utf-8"))
    return TreeHash(agg.hexdigest(), len(files), total, files)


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
    sidecar_only = (not identical and not only_a and not only_b
                    and all(mutable(r) for r in differ))
    return Diff(only_a, only_b, differ, identical=identical, sidecar_only=sidecar_only)
