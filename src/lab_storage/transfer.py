"""Verified copy and move of a dataset directory.

Order for a move (spec §4): guard -> free space -> copy into .lab-storage-partial.<dst> hashing
while streaming -> fsync every written file and directory, then flush the device -> re-read every
written file bypassing the page cache and compare -> replace(partial, dst) -> caller's
on_committed (catalog) -> delete the source.
A failure before the replace into dst leaves the source untouched.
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

JOURNAL_NAME = ".lab-storage-journal"   # listed in fsutil.JUNK_NAMES: never dataset content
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
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | hashing.O_BINARY, 0o644)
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


def copy_tree(src: Path, dst: Path, *, skip_identical: bool = True, overwrite: bool = False,
              on_progress: Callable[[int, int], None] | None = None,
              cancel: Callable[[], bool] | None = None,
              journal: Path | None = None) -> CopyResult:
    """Copy src into dst and verify EVERY file from the device before returning. A destination file that differs is left untouched and reported (ConflictError) unless overwrite=True.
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
    conflicts: list[str] = []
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
        if d.exists():
            if skip_identical and d.stat().st_size == sizes[rel]:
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
            if not overwrite:                       # never clobber a differing file silently
                conflicts.append(rel)
                done += sizes[rel]
                if on_progress:
                    on_progress(done, total)
                continue
        part = d.with_name(d.name + fsutil.PART_SUFFIX)
        try:
            expected[rel] = _copy_stream(s, part)
            fsutil.replace(part, d)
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
    if conflicts:
        raise ConflictError(dst.name, hashing.Diff([], [], sorted(conflicts)))
    return res


class Refused(RuntimeError):
    """Refused: the source is intact and nothing was recorded. Usually nothing was written; if
    the source could not be taken out of reach after the copy, a verified copy may remain at the
    destination, and a rerun completes the move from it (already_present)."""


class VerifyError(RuntimeError):
    """The copy did not verify; the partial was removed and the source is untouched."""


class NotDurable(RuntimeError):
    """macOS could not confirm the drive flushed its cache; the source was kept and nothing was
    recorded. Rerunning the move finds the identical destination and finishes."""


class SourceChanged(RuntimeError):
    """The source changed while it was being moved (a file added, removed or modified). Both
    copies were kept and nothing was recorded; stop the writer and rerun the move."""


class SourceNotRemoved(RuntimeError):
    """The copy is verified and durable, but the source is left over at `remaining`
    (.lab-storage-deleting.<name>). `committed` says whether on_committed ran. Either way, finish
    with finish_source_removal(remaining, dst, on_committed=...): it records the move (idempotent)
    and then deletes the leftover only if every file in it is identical on the destination."""

    def __init__(self, result: "MoveResult", remaining: Path, cause: BaseException, *,
                 committed: bool = True):
        self.result, self.remaining, self.committed = result, Path(remaining), committed
        state = ("moved and recorded" if committed else
                 "NOT recorded, and the source could not be put back")
        super().__init__(f"{result.key}: {state}; the source is at {self.remaining} ({cause}). "
                         "Finish with finish_source_removal(remaining, dst, on_committed=...)")


# Only macOS has a stronger flush than fsync (F_FULLFSYNC); elsewhere fsync + os.sync is the
# best available, so an unconfirmed strong flush is fatal only on macOS.
STRICT_DURABILITY = sys.platform == "darwin"


class ConflictError(RuntimeError):
    """The destination already holds this key with different content; both copies kept.
    `expected` = (source tree hash, destination tree hash) as shown to the user; pass it to
    resolve_conflict so the choice is applied only to that exact state."""

    def __init__(self, key: str, diff: hashing.Diff, src_hash: str = "", dst_hash: str = "",
                 *, stale: bool = False):
        self.key, self.diff = key, diff
        self.expected = (src_hash, dst_hash)
        kind = "only mutable sidecar files differ" if diff.sidecar_only else "data differs"
        lead = ("the copies changed since the diff was shown; review this new diff"
                if stale else "the destination already holds different content for this key")
        super().__init__(
            f"{key}: {lead} ({kind}; differ={diff.differ}, only_source={diff.only_a}, "
            f"only_destination={diff.only_b}). Resolve with keep=source|destination|both.")


@dataclass
class MoveResult:
    state: str                 # "moved" | "already_present" | "kept_both"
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
    # the resume journal lives in the partial: one JSON line {"rel": ..., "sha256": ...} per file
    sizes.append(sum(len(r.encode("utf-8")) + 96 for r in files))
    return fsutil.space_needed(sizes, n_dirs, alloc_unit, appledouble=appledouble)


def _canon(p: Path) -> str:
    s = hashing.nfc(os.path.realpath(p))
    return s.casefold() if sys.platform in ("darwin", "win32", "cygwin") else s


def _overlap(src: Path, dst: Path) -> str | None:
    """Why src and dst are the same folder or nested, or None. A move between overlapping
    paths would delete the only copy (review C1, measured)."""
    a, b = _canon(src), _canon(dst)
    if a == b or (src.exists() and dst.exists() and os.path.samefile(src, dst)):
        return "source and destination are the same folder"
    if b.startswith(a.rstrip(os.sep) + os.sep):
        return "destination is inside the source"
    if a.startswith(b.rstrip(os.sep) + os.sep):
        return "source is inside the destination"
    staging = {_canon(fsutil.partial_path(dst)), _canon(fsutil.aside_path(dst))}
    if a in staging:
        return "source is the destination's own staging folder"
    return None


def _snapshot(root: Path) -> tuple:
    """(rel, size, mtime_ns) per file plus the folder list -- cheap change detection."""
    files = []
    for rel in hashing.iter_files(root):
        st = (root / rel).stat()
        files.append((rel, st.st_size, st.st_mtime_ns))
    return tuple(files), tuple(_iter_dirs(root))


def _require_unchanged(src: Path, before: tuple, key: str) -> None:
    if _snapshot(src) != before:
        raise SourceChanged(f"{key}: the source changed during the move; both copies were "
                            "kept and nothing was recorded. Stop the writer and retry.")


def _prune_partial(partial: Path, src: Path) -> None:
    """Make an OWNED partial hold nothing that is no longer in src (files deleted from the
    source since an interrupted attempt), so the renamed dataset is exactly the verified set."""
    keep_files = {hashing.nfc(r) for r in hashing.iter_files(src)}
    keep_dirs = {hashing.nfc(d) for d in _iter_dirs(src)}
    for rel in hashing.iter_files(partial):
        if rel != JOURNAL_NAME and hashing.nfc(rel) not in keep_files:
            (partial / rel).unlink()
    for rel in reversed(_iter_dirs(partial)):
        if hashing.nfc(rel) not in keep_dirs:
            fsutil.remove_tree(partial / rel)


def _require_real_folder(src: Path, key: str) -> None:
    doomed = fsutil.deleting_path(src)
    if doomed.exists():
        raise Refused(f"{key}: {doomed} is left from an earlier move interrupted after its copy "
                      "was verified; finish it with finish_source_removal(remaining, dst, "
                      "on_committed=...), which records the move before deleting")
    if src.is_symlink() or not src.is_dir():
        raise Refused(f"{key}: source {src} is missing or not a folder (drive unplugged?)")
    if os.path.ismount(src) or not os.access(src.parent, os.W_OK):
        raise Refused(f"{key}: source {src} cannot be removed after the copy (it is a mount "
                      "point or its parent folder is not writable); refusing before copying")


def _name_clashes(src: Path) -> list[str]:
    """Names in src that differ only in case or Unicode normalization: exFAT (and macOS) cannot
    keep them apart, so one would silently replace the other on the destination."""
    seen: dict[str, str] = {}
    clashes = []
    for rel in list(hashing.iter_files(src)) + _iter_dirs(src):
        k = hashing.nfc(rel).casefold()
        if k in seen and seen[k] != rel:
            clashes.append(f"{seen[k]} / {rel}")
        seen.setdefault(k, rel)
    return clashes


def _snapshot_or_refuse(src: Path, key: str) -> tuple:
    try:
        clashes = _name_clashes(src)
        if clashes:
            raise Refused(f"{key}: names differ only in case or normalization ({clashes[:5]}); "
                          "rename them first")
        return _snapshot(src)
    except hashing.SymlinkInDataset as e:
        raise Refused(f"{key}: contains symlinks ({', '.join(e.paths)}); "
                      "replace them with real files or remove them first") from e


def _commit_then_remove_source(src: Path, dst: Path, before: tuple, res: "MoveResult",
                               key: str, on_committed) -> "MoveResult":
    """Take the source out of reach (rename), prove it unchanged, commit, then delete it.
    A tool writing into src after this point fails instead of losing the write (review I3).
    If the check or the commit fails, the source is renamed back and nothing is recorded."""
    doomed = fsutil.deleting_path(src)
    try:
        fsutil.replace(src, doomed)
    except OSError as e:
        raise Refused(f"{key}: the source could not be taken out of reach ({e}); a file in it "
                      "may be open -- close the run in any viewer and retry. The verified copy "
                      f"at {dst} is kept and nothing was recorded.") from e
    try:
        if _snapshot(doomed) != before:
            raise SourceChanged(f"{key}: the source changed during the move; both copies were "
                                "kept and nothing was recorded. Stop the writer and retry.")
        if on_committed:
            on_committed(res)
    except BaseException as original:
        try:
            fsutil.replace(doomed, src)
        except OSError as e:                     # e.g. the tool recreated a non-empty src
            raise SourceNotRemoved(res, doomed, e, committed=False) from original
        raise
    try:
        fsutil.remove_tree(doomed)
    except OSError as e:
        raise SourceNotRemoved(res, doomed, e) from e
    return res


def finish_source_removal(remaining: Path, dst: Path, *, key: str | None = None,
                          on_committed: Callable[["MoveResult"], None] | None = None) -> None:
    """Finish a move whose source removal did not complete (see SourceNotRemoved), including
    one interrupted BEFORE its commit. Deletes the leftover only if every file in it is
    byte-identical in dst (read from the device); first calls on_committed with an
    already_present result so the move is recorded (recording twice is harmless)."""
    remaining, dst = Path(remaining), Path(dst)
    if not remaining.exists():
        return
    key = key or (fsutil.staging_of(remaining.name) or ("", remaining.name))[1]
    a, b = hashing.tree_hash(remaining), hashing.tree_hash(dst, nocache=True)
    extra = sorted(r for r, v in a.files.items() if b.files.get(r) != v)
    if extra:
        raise Refused(f"{remaining} holds files not identical in {dst}: {extra[:10]}; "
                      "not deleting")
    res = MoveResult("already_present", key, b.hexdigest, b.n_files, b.size_bytes)
    res.device_flushed = _require_durable(dst, key)
    if on_committed:
        on_committed(res)
    fsutil.remove_tree(remaining)


def cleanup_partial(dst: Path) -> bool:
    """Remove .lab-storage-partial.<dst> only if it carries OUR journal (another tool's staging
    dir on a shared drive is left alone). Returns True when something was removed."""
    partial = fsutil.partial_path(dst)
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
    """Move one dataset directory. The source is deleted last: after the copy is verified from
    the device, renamed into place and flushed, the source is renamed out of reach, re-checked
    unchanged, and the caller's on_committed hook (the catalog update) has succeeded."""
    src, dst = Path(src), Path(dst)
    key = key or src.name
    with (lock(key) if lock is not None else nullcontext()):
        if guard is not None:
            reason = guard(key)
            if reason:
                raise Refused(reason)
        why = _overlap(src, dst)
        if why:
            raise Refused(f"{key}: {why}; refusing (it would delete the only copy)")
        _require_real_folder(src, key)
        before = _snapshot_or_refuse(src, key)
        clash = fsutil.casefold_collision(dst.parent, dst.name)
        if clash:
            raise Refused(f"{key}: '{clash}' already exists and differs only in case")
        if dst.exists():
            a, b = hashing.tree_hash(src), hashing.tree_hash(dst, nocache=True)
            diff = hashing.diff_trees(a, b, mutable_paths=mutable_paths)
            if not diff.identical:
                raise ConflictError(key, diff, a.hexdigest, b.hexdigest)
            res = MoveResult("already_present", key, a.hexdigest, a.n_files, a.size_bytes)
            res.device_flushed = _require_durable(dst, key)   # an earlier run may not have
            return _commit_then_remove_source(src, dst, before, res, key, on_committed)
        dst.parent.mkdir(parents=True, exist_ok=True)
        partial = fsutil.partial_path(dst)
        journal = partial / JOURNAL_NAME
        if partial.exists():
            if not journal.exists():
                raise Refused(f"{key}: {partial.name} exists but is not owned by lab-storage "
                              "(no journal); another tool may be using it. Remove it by hand.")
            _prune_partial(partial, src)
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
        try:
            copy = copy_tree(src, partial, on_progress=on_progress, cancel=cancel,
                             journal=journal, overwrite=True)   # the partial is our staging
        except Cancelled:
            raise                                  # keep the partial: a rerun resumes it
        except Exception:
            try:
                cleanup_partial(dst)               # ENOSPC, I/O error, vanished source: no orphan
            except OSError as e:                   # keep the copy error as the one reported
                logger.warning("could not remove %s: %s", fsutil.partial_path(dst), e)
            raise
        if not copy.verified:
            fsutil.remove_tree(partial)
            raise VerifyError(f"{key}: " + "; ".join(copy.errors))
        fsutil.replace(partial, dst)
        (dst / JOURNAL_NAME).unlink(missing_ok=True)   # after the rename: a failed rename
        strong = _require_durable(dst, key)            # still leaves an owned partial
        th = hashing.TreeHash.from_files(copy.digests)   # verified digests: no 2nd drive read
        res = MoveResult("moved", key, th.hexdigest, th.n_files, th.size_bytes, copy,
                         device_flushed=strong and copy.device_flushed)
        return _commit_then_remove_source(src, dst, before, res, key, on_committed)


def find_leftovers(folder: Path) -> list[Path]:
    """This library's hidden folders in `folder`: journal-owned `.lab-storage-partial.<name>`
    staging, `.lab-storage-replaced.<name>` asides from an interrupted keep=source (they hold the
    PREVIOUS destination), and `.lab-storage-deleting.<name>` sources whose removal did not
    finish. For display and cleanup; another tool's `.partial` (no journal) is never listed."""
    out = []
    for p in sorted(Path(folder).iterdir()):
        if not p.is_dir():
            continue
        kind = fsutil.staging_of(p.name)
        if kind is None:
            continue
        if kind[0] in ("replaced", "deleting"):
            out.append(p)
        elif kind[0] == "partial" and (p / JOURNAL_NAME).exists():
            out.append(p)
    return out


def _roll_back_interrupted_swap(src: Path, dst: Path, aside: Path, key: str) -> None:
    """An earlier keep='source' set the old destination aside and did not finish. Restore the
    state the user decided on: put the aside back if dst is missing, or if dst holds nothing
    that is not also in src (it is our own interrupted copy). Otherwise refuse."""
    if not aside.exists():
        return
    if dst.exists():
        d = hashing.diff_trees(hashing.tree_hash(src), hashing.tree_hash(dst, nocache=True))
        if d.differ or d.only_b:
            raise Refused(f"{key}: {aside.name} holds the previous destination from an "
                          f"interrupted keep=source, and {dst.name} has content not in the "
                          "source; resolve by hand")
        fsutil.remove_tree(dst)
    fsutil.replace(aside, dst)


def resolve_conflict(src: Path, dst: Path, *, keep: str, key: str | None = None,
                     expected: tuple[str, str] | None = None,
                     guard: Callable[[str], str | None] | None = None,
                     lock: Callable[[str], ContextManager] | None = None,
                     on_committed: Callable[[MoveResult], None] | None = None,
                     on_progress: Callable[[int, int], None] | None = None,
                     cancel: Callable[[], bool] | None = None,
                     alloc_unit: int | None = None, free_bytes: int | None = None,
                     appledouble: bool | None = None) -> MoveResult:
    """Explicit way out of a ConflictError, chosen by the user.
    `expected` is ConflictError.expected -- the (source, destination) state the user saw. The
    choice is applied only if both copies still hash to it; otherwise a fresh ConflictError is
    raised and nothing changes. An interrupted earlier keep='source' is rolled back first.
    keep="source": replace the destination with the source (old copy set aside, removed only
      after the new copy is committed); the source is then deleted by move_dataset.
    keep="destination": the destination stays; after a durable flush the source is taken out
      of reach, re-checked unchanged, committed and deleted.
    keep="both": change nothing; the caller records both locations."""
    src, dst = Path(src), Path(dst)
    key = key or src.name
    if keep not in ("source", "destination", "both"):
        raise ValueError(f"keep must be source, destination or both, not {keep!r}")
    if keep == "both":
        th = hashing.tree_hash(src)
        return MoveResult("kept_both", key, th.hexdigest, th.n_files, th.size_bytes)
    if expected is None:
        raise ValueError("keep=source|destination needs expected=ConflictError.expected "
                         "(the state the user decided on)")
    with (lock(key) if lock is not None else nullcontext()):
        if guard is not None:
            reason = guard(key)
            if reason:
                raise Refused(reason)
        why = _overlap(src, dst)
        if why:
            raise Refused(f"{key}: {why}; refusing (it would delete the only copy)")
        _require_real_folder(src, key)
        aside = fsutil.aside_path(dst)
        _roll_back_interrupted_swap(src, dst, aside, key)
        if not dst.exists():
            raise Refused(f"{key}: the destination is gone; nothing to resolve")
        before = _snapshot_or_refuse(src, key)
        a, b = hashing.tree_hash(src), hashing.tree_hash(dst, nocache=True)
        if (a.hexdigest, b.hexdigest) != tuple(expected):
            raise ConflictError(key, hashing.diff_trees(a, b), a.hexdigest, b.hexdigest,
                                stale=True)
        if keep == "destination":
            res = MoveResult("already_present", key, b.hexdigest, b.n_files, b.size_bytes)
            res.device_flushed = _require_durable(dst, key)
            return _commit_then_remove_source(src, dst, before, res, key, on_committed)
        _require_unchanged(src, before, key)
        fsutil.replace(dst, aside)                   # old copy kept until the new one is committed
        try:
            res = move_dataset(src, dst, key=key, on_committed=on_committed,
                               on_progress=on_progress, cancel=cancel, alloc_unit=alloc_unit,
                               free_bytes=free_bytes, appledouble=appledouble)
        except BaseException:
            if not dst.exists() and aside.exists():
                fsutil.replace(aside, dst)           # the new copy never landed: put the old back
            raise
        try:
            fsutil.remove_tree(aside)
        except OSError as e:                     # the move is done; do not report it as failed
            logger.warning("could not remove %s: %s", aside, e)
        return res
