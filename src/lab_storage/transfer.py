"""Verified copy and move of a dataset directory.

Order for a move (spec §4): guard -> free space -> copy into <dst>.partial hashing while
streaming -> fsync every written file and directory, then flush the device -> re-read every written file bypassing the page cache and compare
-> os.replace(partial, dst) -> caller's on_committed (catalog) -> delete the source.
A failure before os.replace leaves the source untouched.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, ContextManager

from . import fsutil, hashing

JOURNAL_NAME = ".lab-storage-journal"
CHUNK = hashing.CHUNK
logger = logging.getLogger(__name__)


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


class Refused(RuntimeError):
    """The move was not started; nothing changed."""


class VerifyError(RuntimeError):
    """The copy did not verify; the partial was removed and the source is untouched."""


class NotDurable(RuntimeError):
    """macOS could not confirm the drive flushed its cache; the source was kept and nothing was
    recorded. Rerunning the move finds the identical destination and finishes."""


# Only macOS has a stronger flush than fsync (F_FULLFSYNC); elsewhere fsync + os.sync is the
# best available, so an unconfirmed strong flush is fatal only on macOS.
STRICT_DURABILITY = sys.platform == "darwin"


class ConflictError(RuntimeError):
    """The destination already holds this key with different content; both copies kept."""

    def __init__(self, key: str, diff: hashing.Diff):
        self.key, self.diff = key, diff
        kind = "only mutable sidecar files differ" if diff.sidecar_only else "data differs"
        super().__init__(
            f"{key}: destination already exists and the copies diverged after the move "
            f"({kind}; differ={diff.differ}, only_source={diff.only_a}, "
            f"only_destination={diff.only_b}). Resolve with keep=source|destination|both.")


@dataclass
class MoveResult:
    state: str                 # "moved" | "already_present"
    key: str
    content_hash: str
    n_files: int
    size_bytes: int
    copy: CopyResult | None = None
    # True only when BOTH the copy's flush and the post-rename flush ran F_FULLFSYNC. False is
    # conservative: on macOS a completed move already passed _require_durable.
    device_flushed: bool = False


def _require_durable(dst: Path, key: str) -> bool:
    """Flush dst's entries and its parent (where the rename landed) to the device. Raises
    NotDurable on macOS when F_FULLFSYNC did not run, BEFORE anything is recorded or deleted."""
    strong = fsutil.flush_paths([dst, dst.parent])
    if STRICT_DURABILITY and not strong:
        raise NotDurable(f"{dst.name}: the drive did not confirm a full cache flush; the source "
                         f"was kept and nothing was recorded. Retry the move for {key}.")
    return strong


def _needed_bytes(src: Path, alloc_unit: int, appledouble: bool) -> int:
    files = hashing.iter_files(src)
    n_dirs = 1 + len(_iter_dirs(src))                 # the dataset directory + every subdir
    sizes = [(src / r).stat().st_size for r in files]
    # the resume journal lives in the partial: one "<64-hex digest>  <rel>\n" line per file
    sizes.append(sum(len(r.encode("utf-8")) + 67 for r in files))
    return fsutil.space_needed(sizes, n_dirs, alloc_unit, appledouble=appledouble)


def cleanup_partial(dst: Path) -> bool:
    """Remove <dst>.partial only if it carries OUR journal (another tool's staging dir on a
    shared drive is left alone). Returns True when something was removed."""
    partial = Path(dst).with_name(Path(dst).name + fsutil.PARTIAL_SUFFIX)
    if partial.is_dir() and (partial / JOURNAL_NAME).exists():
        fsutil.remove_tree(partial)
        return True
    return False


def move_dataset(src: Path, dst: Path, *, key: str | None = None,
                 guard: Callable[[str], str | None] | None = None,
                 lock: Callable[[str], ContextManager] | None = None,
                 on_committed: Callable[[MoveResult], None] | None = None,
                 on_progress: Callable[[int, int], None] | None = None,
                 cancel: Callable[[], bool] | None = None,
                 mutable_paths: tuple = (),
                 alloc_unit: int | None = None, free_bytes: int | None = None,
                 appledouble: bool | None = None) -> MoveResult:
    """Move one dataset directory. Source is deleted last, only after verify + rename + the
    caller's on_committed hook (the catalog update) all succeeded."""
    src, dst = Path(src), Path(dst)
    key = key or src.name
    if guard is not None:
        reason = guard(key)
        if reason:
            raise Refused(reason)
    with (lock(key) if lock is not None else nullcontext()):
        try:
            hashing.iter_files(src)                # exFAT cannot hold symlinks: refuse up front
        except hashing.SymlinkInDataset as e:
            raise Refused(f"{key}: contains symlinks ({', '.join(e.paths)}); "
                          "replace them with real files or remove them first") from e
        clash = fsutil.casefold_collision(dst.parent, dst.name)
        if clash:
            raise Refused(f"{key}: '{clash}' already exists and differs only in case")
        if dst.exists():
            a, b = hashing.tree_hash(src), hashing.tree_hash(dst, nocache=True)
            diff = hashing.diff_trees(a, b, mutable_paths=mutable_paths)
            if not diff.identical:
                raise ConflictError(key, diff)
            res = MoveResult("already_present", key, a.hexdigest, a.n_files, a.size_bytes)
            res.device_flushed = _require_durable(dst, key)   # an earlier run may not have
            if on_committed:
                on_committed(res)
            fsutil.remove_tree(src)
            return res
        dst.parent.mkdir(parents=True, exist_ok=True)
        from .drives import alloc_unit as _alloc, fs_type_of
        try:
            unit = alloc_unit or _alloc(str(dst.parent))
        except OSError as e:                     # never guess: a guess under-counts space
            raise Refused(f"{key}: cannot read the destination's allocation unit ({e})") from e
        free = free_bytes if free_bytes is not None else fsutil.shutil.disk_usage(dst.parent).free
        if appledouble is None:
            appledouble = (sys.platform == "darwin"
                           and fs_type_of(str(dst.parent)) in fsutil.APPLEDOUBLE_FS)
        need = _needed_bytes(src, unit, appledouble)
        if need > free:
            raise Refused(f"{key}: needs {need} bytes on the destination "
                          f"(allocation unit {unit}), only {free} free")
        partial = dst.with_name(dst.name + fsutil.PARTIAL_SUFFIX)
        journal = partial / JOURNAL_NAME
        try:
            copy = copy_tree(src, partial, on_progress=on_progress, cancel=cancel,
                             journal=journal)
        except Cancelled:
            raise                                  # keep the partial: a rerun resumes it
        except Exception:
            try:
                cleanup_partial(dst)               # ENOSPC, I/O error, vanished source: no orphan
            except OSError as e:                   # keep the copy error as the one reported
                logger.warning("could not remove %s.partial: %s", dst, e)
            raise
        if not copy.verified:
            fsutil.remove_tree(partial)
            raise VerifyError(f"{key}: " + "; ".join(copy.errors))
        journal.unlink(missing_ok=True)
        os.replace(partial, dst)
        strong = _require_durable(dst, key)        # the rename is durable before anything else
        th = hashing.TreeHash.from_files(copy.digests)   # verified digests: no 2nd drive read
        res = MoveResult("moved", key, th.hexdigest, th.n_files, th.size_bytes, copy,
                         device_flushed=strong and copy.device_flushed)
        if on_committed:
            on_committed(res)
        fsutil.remove_tree(src)
        return res
