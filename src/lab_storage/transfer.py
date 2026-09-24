"""Verified copy and move of a dataset directory.

Order for a move (spec §4): guard -> free space -> copy into <dst>.partial hashing while
streaming -> fsync every written file and directory, then flush the device -> re-read every written file bypassing the page cache and compare
-> os.replace(partial, dst) -> caller's on_committed (catalog) -> delete the source.
A failure before os.replace leaves the source untouched.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, ContextManager

from . import fsutil, hashing

JOURNAL_NAME = ".lab-storage-journal"
CHUNK = hashing.CHUNK


class Cancelled(RuntimeError):
    """The caller's cancel() returned True; everything verified so far is journaled."""


@dataclass
class CopyResult:
    files_copied: int = 0
    files_skipped: int = 0
    bytes_copied: int = 0
    errors: list = field(default_factory=list)
    verified_from_cache: bool = False
    device_flushed: bool = False      # True when the strong device flush (F_FULLFSYNC) ran
    digests: dict = field(default_factory=dict)   # NFC rel -> (size, sha256), every file

    @property
    def verified(self) -> bool:
        return not self.errors


def _load_journal(journal: Path | None) -> dict:
    """rel -> sha256 of files verified on an earlier run. JSON lines (safe for any file name);
    a torn last line from a crash mid-append is ignored."""
    out = {}
    if journal is not None and journal.exists():
        for line in journal.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                out[rec["rel"]] = rec["sha256"]
            except (json.JSONDecodeError, KeyError, TypeError):
                continue
    return out


def _append_journal(journal: Path | None, rel: str, digest: str) -> None:
    if journal is None:
        return
    journal.parent.mkdir(parents=True, exist_ok=True)
    with open(journal, "a", encoding="utf-8") as f:
        f.write(json.dumps({"rel": rel, "sha256": digest}) + "\n")


def _copy_stream(src: Path, dst: Path) -> tuple[str, int]:
    """Plain read/write loop (no xattrs, so no copied AppleDouble data) hashing as it streams.
    On macOS the destination is written with F_NOCACHE: the later verify read (also F_NOCACHE)
    then has no cached pages to return and must read the device (review C1, measured).
    Returns (sha256, bytes streamed) -- the size of what was actually hashed and written."""
    h = hashlib.sha256()
    n = 0
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        if sys.platform == "darwin":
            import fcntl
            fcntl.fcntl(fd, hashing.F_NOCACHE, 1)
        with open(src, "rb") as fi:
            while True:
                b = fi.read(CHUNK)
                if not b:
                    break
                h.update(b)
                n += len(b)
                view = memoryview(b)
                while view:
                    view = view[os.write(fd, view):]
    finally:
        os.close(fd)
    return h.hexdigest(), n


def _iter_dirs(root: Path) -> list[str]:
    """Relative POSIX paths of every non-junk directory under root, so empty ones are copied."""
    out = []
    for dirpath, dirnames, _files in os.walk(root):
        dirnames[:] = [d for d in dirnames if not fsutil.is_junk(d)]
        out.extend(Path(dirpath, d).relative_to(root).as_posix() for d in dirnames)
    return sorted(out)


def copy_tree(src: Path, dst: Path, *, skip_identical: bool = True,
              on_progress: Callable[[int, int], None] | None = None,
              cancel: Callable[[], bool] | None = None,
              journal: Path | None = None) -> CopyResult:
    """Copy src into dst and verify EVERY file from the device before returning.
    The journal and the size+hash skip check only save REWRITING a file already present;
    each file, written or skipped, is flushed, evicted from the page cache and re-hashed.
    A failure mid-file removes that file's .part before the error propagates."""
    src, dst = Path(src), Path(dst)
    files = hashing.iter_files(src)
    sizes = {rel: (src / rel).stat().st_size for rel in files}
    total = sum(sizes.values())
    done = 0
    verified_before = _load_journal(journal)
    expected: dict[str, tuple[str, int]] = {}      # rel -> (sha256, bytes) every file must match
    res = CopyResult()
    dirs = _iter_dirs(src)
    dst.mkdir(parents=True, exist_ok=True)
    if journal is not None:                        # ownership marker, before any data is written
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.touch(exist_ok=True)
    for rel in dirs:
        (dst / rel).mkdir(parents=True, exist_ok=True)
    for rel in files:
        if cancel is not None and cancel():
            raise Cancelled(f"cancelled before {rel}")
        s, d = src / rel, dst / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        if skip_identical and d.exists() and d.stat().st_size == sizes[rel]:
            src_digest, _b, n_src = hashing._hash_path(s, False)
            if rel in verified_before:
                dst_digest = verified_before[rel]
            else:
                hashing.evict(d)
                dst_digest = hashing.hash_file(d, nocache=True)[0]
            if src_digest == dst_digest:
                expected[rel] = (src_digest, n_src)
                res.files_skipped += 1
                done += sizes[rel]
                if on_progress:
                    on_progress(done, total)
                continue
        part = d.with_name(d.name + fsutil.PART_SUFFIX)
        try:
            expected[rel] = _copy_stream(s, part)
            os.replace(part, d)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        res.files_copied += 1
        res.bytes_copied += expected[rel][1]
        done += sizes[rel]
        if on_progress:
            on_progress(done, total)
    # Every file (written AND skipped), then every directory deepest first, then dst and its
    # parent LAST: flush_paths forces the device cache through the last path.
    paths = ([dst / r for r in expected] + [dst / r for r in reversed(dirs)]
             + [dst, dst.parent])
    res.device_flushed = fsutil.flush_paths(paths)
    for rel in dirs:
        if not (dst / rel).is_dir():
            res.errors.append(f"{rel}/: directory missing after copy")
    for rel, (digest, n) in expected.items():
        evicted = hashing.evict(dst / rel)
        got, bypassed = hashing.hash_file(dst / rel, nocache=True)
        res.verified_from_cache = res.verified_from_cache or not (evicted and bypassed)
        if got != digest:
            res.errors.append(f"{rel}: hash mismatch after copy")
            continue
        res.digests[hashing.nfc(rel)] = (n, digest)     # size = bytes actually hashed
        if verified_before.get(rel) != digest:
            _append_journal(journal, rel, digest)
    return res
