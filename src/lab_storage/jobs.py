"""One persisted job at a time. The file path is supplied by the tool. `mode` is an open
string (move, restore, copy, ...) echoed in every snapshot, so a UI can always show what
actually ran (Vention lesson: a MOVE once silently ran as a COPY).

Thread-safe: a worker thread updates while a request handler reads; readers get copies.
A job still `running` when the store is reopened reads `interrupted`. Cancellation is a
flag the worker polls: pass `cancel=store.cancel_requested` to copy_tree/move_dataset."""
from __future__ import annotations

import copy
import json
import threading
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .fsutil import atomic_write_json

TERMINAL = ("done", "failed", "cancelled", "interrupted")
# changed only through start / finish / add_error / request_cancel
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


class JobStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._job: JobSnapshot | None = None
        if self.path.exists():
            try:
                self._job = JobSnapshot(**json.loads(self.path.read_text(encoding="utf-8-sig")))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError) as e:
                raise JobError(f"{self.path}: unreadable job file ({e}); move it aside to "
                               "start fresh") from e
            if self._job.state == "running":
                self._job.state = "interrupted"
                self._save()

    def _save(self) -> None:
        atomic_write_json(self.path, self._job.as_dict())

    def _running(self) -> JobSnapshot:
        if self._job is None or self._job.state != "running":
            raise JobError("no running job")
        return self._job

    def current(self) -> JobSnapshot | None:
        with self._lock:
            return copy.deepcopy(self._job)

    def cancel_requested(self) -> bool:
        with self._lock:
            return bool(self._job is not None and self._job.state == "running"
                        and self._job.cancel_requested)

    def start(self, mode: str, items: list, *, now: str) -> JobSnapshot:
        with self._lock:
            if self._job is not None and self._job.state == "running":
                raise JobBusy(f"job {self._job.job_id} is still running")
            self._job = JobSnapshot(job_id=uuid.uuid4().hex[:12], state="running", mode=mode,
                                    items=list(items), items_total=len(items),
                                    started_at=now, updated_at=now)
            self._save()
            return copy.deepcopy(self._job)

    def update(self, *, now: str, persist: bool = False, **changes) -> JobSnapshot:
        unknown = set(changes) - _FIELDS
        if unknown:
            raise JobError(f"JobSnapshot has no field(s) {sorted(unknown)}")
        protected = set(changes) & _PROTECTED
        if protected:
            raise JobError(f"{sorted(protected)} change only via start/finish/add_error/"
                           "request_cancel")
        with self._lock:
            job = self._running()
            for k, v in changes.items():
                setattr(job, k, v)
            job.updated_at = now
            if persist:
                self._save()
            return copy.deepcopy(job)

    def add_error(self, msg: str, *, now: str) -> None:
        with self._lock:
            job = self._running()
            job.errors.append(msg)
            job.updated_at = now
            self._save()

    def request_cancel(self, *, now: str) -> None:
        with self._lock:
            job = self._running()
            job.cancel_requested = True
            job.updated_at = now
            self._save()

    def finish(self, state: str, *, now: str) -> JobSnapshot:
        if state not in TERMINAL:
            raise JobError(f"finish state must be one of {TERMINAL}")
        with self._lock:
            job = self._running()
            job.state = state
            job.updated_at = now
            self._save()
            return copy.deepcopy(job)
