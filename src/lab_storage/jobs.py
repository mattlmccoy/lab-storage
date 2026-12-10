"""One persisted job at a time. The file path is supplied by the tool. `mode` is an open
string (move, restore, copy, ...) echoed in every snapshot, so a UI can always show what
actually ran (Vention lesson: a MOVE once silently ran as a COPY).

A RUNNING job is proven by an OS lock (`<jobs>.lock`) held by the store that started it,
not by the file: any other JobStore on the same file -- another instance in this process or
another process -- is an OBSERVER that re-reads the file, cannot start or change the job, and
can only request cancellation (`<jobs>.cancel`, polled by the owner). A job recorded as
running whose lock nobody holds (the owner crashed) reads `interrupted` and can be resumed.

Thread-safe within a store: a worker thread updates while a request handler reads copies.
Pass `cancel=store.cancel_requested` to copy_tree/move_dataset."""
from __future__ import annotations

import copy
import json
import os
import threading
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .fsutil import atomic_write_json
from .identity import MarkerError, _try_lock, _unlock

STATES = ("running", "done", "failed", "cancelled", "interrupted")
TERMINAL = STATES[1:]
# changed only through start / resume / finish / add_error / request_cancel
_PROTECTED = frozenset({"job_id", "state", "mode", "items", "items_total", "started_at",
                        "errors", "cancel_requested", "updated_at"})


class JobError(RuntimeError):
    """The job file or the requested job operation is invalid; nothing was changed."""


class JobBusy(JobError):
    """A job is still running."""


@dataclass
class JobSnapshot:
    job_id: str
    state: str
    mode: str
    items: list
    items_total: int
    items_done: int = 0
    current: str = ""
    bytes_done: int = 0
    bytes_total: int = 0
    files_copied: int = 0
    files_skipped: int = 0
    errors: list = field(default_factory=list)
    cancel_requested: bool = False
    started_at: str = ""
    updated_at: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


_FIELDS = frozenset(f.name for f in fields(JobSnapshot))


def _load(path: Path) -> JobSnapshot | None:
    if not path.exists():
        return None
    try:
        job = JobSnapshot(**json.loads(path.read_text(encoding="utf-8-sig")))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError) as e:
        raise JobError(f"{path}: unreadable job file ({e}); move it aside to start fresh") from e
    if (job.state not in STATES or not isinstance(job.items, list)
            or not isinstance(job.errors, list) or not isinstance(job.items_total, int)
            or not isinstance(job.mode, str)):
        raise JobError(f"{path}: invalid job file (state={job.state!r}); move it aside")
    return job


class JobStore:
    def __init__(self, path: Path):
        self.path = Path(os.path.realpath(path))
        self._lockpath = self.path.with_name(self.path.name + ".lock")
        self._cancelpath = self.path.with_name(self.path.name + ".cancel")
        self._lock = threading.Lock()
        self._owner_fd: int | None = None
        self._job = self._reclassify_if_orphaned(_load(self.path))

    # -- ownership -------------------------------------------------------------------
    def _try_own(self) -> int | None:
        self._lockpath.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lockpath, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o644)
        try:
            got = _try_lock(fd)
        except MarkerError as e:
            os.close(fd)
            raise JobError(f"cannot lock {self._lockpath} ({e}); keep the jobs file on a "
                           "local disk") from e
        if got:
            return fd
        os.close(fd)
        return None

    def _cancel_for(self, job_id: str) -> bool:
        """True if the cancel file targets this job (a late click aimed at an earlier job
        never cancels the next one)."""
        try:
            return self._cancelpath.read_text(encoding="utf-8").strip() == job_id
        except OSError:
            return False

    @staticmethod
    def _release(fd: int) -> None:
        try:
            _unlock(fd)
        finally:
            os.close(fd)

    def _reclassify_if_orphaned(self, job: JobSnapshot | None) -> JobSnapshot | None:
        """A job recorded as running whose lock nobody holds lost its owner (crash): record it
        as interrupted, folding in a cancel that was pending for it. The file is re-read UNDER
        the lock -- the owner may have finished between the caller's read and now."""
        if job is None or job.state != "running":
            return job
        fd = self._try_own()
        if fd is None:
            return job                                    # a live owner holds it
        try:
            job = _load(self.path)
            if job is None or job.state != "running":
                return job                                # it finished meanwhile
            job.state = "interrupted"
            job.cancel_requested = job.cancel_requested or self._cancel_for(job.job_id)
            atomic_write_json(self.path, job.as_dict())
            self._cancelpath.unlink(missing_ok=True)
            return job
        finally:
            self._release(fd)

    def _owned(self) -> JobSnapshot:
        if self._owner_fd is None:
            live = _load(self.path)
            if live is not None and live.state == "running":
                raise JobError("another store owns the running job; observers can only read "
                               "and request_cancel()")
            raise JobError("no running job")
        return self._job

    # -- reading ---------------------------------------------------------------------
    def current(self) -> JobSnapshot | None:
        with self._lock:
            if self._owner_fd is None:
                self._job = self._reclassify_if_orphaned(_load(self.path))   # observers always see the file
            return copy.deepcopy(self._job)

    def cancel_requested(self) -> bool:
        with self._lock:
            job = self._job if self._owner_fd is not None else _load(self.path)
            if job is None or job.state != "running":
                return False
            return job.cancel_requested or self._cancel_for(job.job_id)

    # -- lifecycle -------------------------------------------------------------------
    def _begin(self, job: JobSnapshot) -> JobSnapshot:
        if self._owner_fd is not None:
            raise JobBusy(f"job {self._job.job_id} is still running")
        fd = self._try_own()
        if fd is None:
            raise JobBusy("another store is running a job on this file")
        try:
            self._cancelpath.unlink(missing_ok=True)
            atomic_write_json(self.path, job.as_dict())
        except BaseException:
            self._release(fd)
            raise
        self._owner_fd, self._job = fd, job
        return copy.deepcopy(job)

    def start(self, mode: str, items: list, *, now: str,
              discard_interrupted: bool = False) -> JobSnapshot:
        with self._lock:
            old = self._job if self._owner_fd is not None else _load(self.path)
            if old is not None and old.state == "interrupted" and not discard_interrupted:
                raise JobError(f"job {old.job_id} was interrupted; resume() it, or start(..., "
                               "discard_interrupted=True) to replace it")
            job = JobSnapshot(job_id=uuid.uuid4().hex[:12], state="running", mode=mode,
                              items=list(items), items_total=len(items),
                              started_at=now, updated_at=now)
            return self._begin(job)

    def resume(self, *, now: str) -> JobSnapshot:
        """Continue an interrupted job: same id, mode, items and progress; the adapter picks up
        after items_done (the copy journal makes re-copying cheap and safe)."""
        with self._lock:
            old = self._job if self._owner_fd is not None else _load(self.path)
            if old is None or old.state != "interrupted":
                raise JobError("only an interrupted job can be resumed")
            job = copy.deepcopy(old)
            job.state, job.cancel_requested, job.updated_at = "running", False, now
            return self._begin(job)

    def update(self, *, now: str, persist: bool = False, **changes) -> JobSnapshot:
        unknown = set(changes) - _FIELDS
        if unknown:
            raise JobError(f"JobSnapshot has no field(s) {sorted(unknown)}")
        protected = set(changes) & _PROTECTED
        if protected:
            raise JobError(f"{sorted(protected)} change only via start/resume/finish/"
                           "add_error/request_cancel")
        with self._lock:
            job = self._owned()
            for k, v in changes.items():
                setattr(job, k, v)
            job.updated_at = now
            if persist:
                atomic_write_json(self.path, job.as_dict())
            return copy.deepcopy(job)

    def add_error(self, msg: str, *, now: str) -> None:
        with self._lock:
            job = self._owned()
            job.errors.append(msg)
            job.updated_at = now
            atomic_write_json(self.path, job.as_dict())

    def request_cancel(self, *, now: str) -> None:
        """Owner or observer. Observers signal through the cancel file the owner polls."""
        with self._lock:
            if self._owner_fd is not None:
                self._job.cancel_requested = True
                self._job.updated_at = now
                atomic_write_json(self.path, self._job.as_dict())
                return
            live = _load(self.path)
            if live is None or live.state != "running":
                raise JobError("no running job")
            self._cancelpath.write_text(live.job_id, encoding="utf-8")

    def finish(self, state: str, *, now: str) -> JobSnapshot:
        if state not in TERMINAL:
            raise JobError(f"finish state must be one of {TERMINAL}")
        with self._lock:
            job = self._owned()
            job.cancel_requested = job.cancel_requested or self._cancel_for(job.job_id)
            job.state = state
            job.updated_at = now
            atomic_write_json(self.path, job.as_dict())
            self._cancelpath.unlink(missing_ok=True)
            fd, self._owner_fd = self._owner_fd, None
            self._release(fd)
            return copy.deepcopy(job)
