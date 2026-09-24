"""Where each dataset lives, so a dataset on an unplugged drive stays visible (offline) instead
of vanishing. content_hash is a snapshot from move time -- a hint, never truth: recompute it
from disk before any decision that depends on it.

Writes go through Catalog.transaction(path): an OS lock, a fresh read, the change, a durable
save. A Catalog opened directly is read-only (review I1: two writers lost an update)."""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterator

from .fsutil import atomic_write_json
from .hashing import nfc

SCHEMA = 1
_held = threading.local()        # catalog locks held by this thread (transactions don't nest)


class CatalogError(RuntimeError):
    """The catalog cannot be read or changed safely; nothing was written."""


def _k(key: str) -> str:
    """Lookup form of a dataset key: NFC (exFAT lists names NFD) and case-folded."""
    return nfc(key).casefold()


@dataclass
class Entry:
    key: str
    locations: list
    drive_labels: dict = field(default_factory=dict)
    size_bytes: int = 0
    n_files: int = 0
    content_hash: str = ""
    moved_at: str = ""
    last_seen_at: str = ""


class Catalog:
    def __init__(self, path: Path, *, _writable: bool = False):
        self.path = Path(path)
        self._writable = _writable
        self._entries: dict[str, Entry] = {}
        self._drives: dict[str, dict] = {}
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
                raise CatalogError(f"{self.path}: cannot be read ({e}); not overwriting it") from e
            if not isinstance(data, dict) or data.get("schema") != SCHEMA:
                raise CatalogError(f"{self.path}: unsupported catalog schema")
            try:
                for e in data.get("entries", []):
                    entry = Entry(**e)
                    k = _k(entry.key)
                    if k in self._entries:
                        raise CatalogError(f"{self.path}: duplicate key {entry.key!r}")
                    self._entries[k] = entry
                self._drives = dict(data.get("drives", {}))
            except (TypeError, ValueError, AttributeError) as e:
                raise CatalogError(f"{self.path}: malformed entry ({e}); not overwriting it") from e

    def _require_writable(self) -> None:
        if not self._writable:
            raise CatalogError("open the catalog with Catalog.transaction(path) to change it")

    @classmethod
    @contextmanager
    def transaction(cls, path: Path, *, timeout: float = 10.0) -> Iterator["Catalog"]:
        """Locked read-modify-write. Saves durably on normal exit; writes nothing if the body
        raises. NOT reentrant: a nested transaction on the same catalog in the same thread
        fails immediately. The lock file sits next to the catalog and is never deleted."""
        from .identity import MarkerError, _locked
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)     # first run: create the state folder
        lock = path.with_name(path.name + ".lock")
        held = getattr(_held, "paths", None)
        if held is None:
            held = _held.paths = set()
        key = str(lock.resolve())
        if key in held:
            raise CatalogError(f"{path}: catalog transactions are not reentrant; this thread "
                               "already holds this catalog's transaction")
        ctx = _locked(lock, timeout)
        try:
            ctx.__enter__()
        except MarkerError as e:
            raise CatalogError(f"{path}: timed out after {timeout}s waiting for the catalog "
                               "lock (another writer holds it)") from e
        held.add(key)
        try:
            c = cls(path, _writable=True)
            yield c
            c.save()
        finally:
            held.discard(key)
            ctx.__exit__(None, None, None)

    def save(self) -> None:
        self._require_writable()
        atomic_write_json(self.path, {
            "schema": SCHEMA,
            "entries": [asdict(e) for e in sorted(self._entries.values(), key=lambda e: e.key)],
            "drives": self._drives}, durable=True)   # the move deletes the source right after

    def get(self, key: str) -> Entry | None:
        return self._entries.get(_k(key))

    def entries(self) -> list[Entry]:
        return sorted(self._entries.values(), key=lambda e: e.key)

    def _existing(self, key: str) -> Entry:
        e = self._entries.get(_k(key))
        if e is None:
            raise CatalogError(f"{key!r} is not in the catalog")
        if e.key != key:
            raise CatalogError(f"{key!r} clashes with catalog entry {e.key!r} (case or "
                               "normalization differs); rename one of them")
        return e

    def record(self, key: str, *, locations: list, drive_labels: dict | None = None,
               size_bytes: int, n_files: int, content_hash: str, now: str) -> Entry:
        """First registration only. Raises if the key (in any spelling) is already present."""
        self._require_writable()
        if _k(key) in self._entries:
            raise CatalogError(f"{key!r} is already in the catalog as "
                               f"{self._entries[_k(key)].key!r}; use record_move/add_location")
        e = Entry(key=key, locations=list(dict.fromkeys(locations)),
                  drive_labels=dict(drive_labels or {}), size_bytes=size_bytes,
                  n_files=n_files, content_hash=content_hash, moved_at=now, last_seen_at=now)
        self._entries[_k(key)] = e
        return e

    def record_move(self, key: str, *, src_loc: str, dst_loc: str, dst_label: str | None = None,
                    size_bytes: int, n_files: int, content_hash: str, now: str) -> Entry:
        """A completed move: drop src_loc, add dst_loc, keep every other location (an offline
        drive's copy stays listed). Registers the dataset if the catalog has not seen it."""
        self._require_writable()
        if _k(key) not in self._entries:
            return self.record(key, locations=[dst_loc],
                               drive_labels={dst_loc: dst_label} if dst_label else None,
                               size_bytes=size_bytes, n_files=n_files,
                               content_hash=content_hash, now=now)
        e = self._existing(key)
        e.locations = list(dict.fromkeys([x for x in e.locations if x != src_loc] + [dst_loc]))
        e.drive_labels.pop(src_loc, None)
        if dst_label:
            e.drive_labels[dst_loc] = dst_label
        e.size_bytes, e.n_files, e.content_hash = size_bytes, n_files, content_hash
        e.moved_at = e.last_seen_at = now
        return e

    def add_location(self, key: str, loc: str, *, label: str | None = None, now: str) -> None:
        self._require_writable()
        e = self._existing(key)
        if loc not in e.locations:
            e.locations.append(loc)
        if label:
            e.drive_labels[loc] = label
        e.last_seen_at = now

    def remove_location(self, key: str, loc: str, *, now: str) -> None:
        self._require_writable()
        e = self._existing(key)
        remaining = [x for x in e.locations if x != loc]
        if not remaining:
            raise CatalogError(f"{key!r}: removing {loc!r} would leave no location; "
                               "use forget() if the dataset is really gone")
        e.locations = remaining
        e.drive_labels.pop(loc, None)
        e.last_seen_at = now

    def forget(self, key: str) -> None:
        self._require_writable()
        self._entries.pop(_k(key), None)

    def note_drive(self, drive_key: str, *, label: str, mount: str, now: str) -> None:
        self._require_writable()
        self._drives[drive_key] = {"label": label, "last_mount": mount, "last_seen_at": now}

    def drives(self) -> dict:
        return dict(self._drives)

    def rekey_drive(self, old: str, new: str) -> None:
        self._require_writable()
        if old in self._drives:
            moved = self._drives.pop(old)
            kept = self._drives.get(new)
            if kept is None or moved.get("last_seen_at", "") > kept.get("last_seen_at", ""):
                self._drives[new] = moved
        for e in self._entries.values():
            e.locations = list(dict.fromkeys(new if x == old else x for x in e.locations))
            if old in e.drive_labels:
                e.drive_labels[new] = e.drive_labels.pop(old)

    def on_drive(self, drive_key: str) -> list[Entry] | None:
        """Datasets recorded on drive_key; None if the catalog has never seen that drive
        (unknown is not evidence of empty)."""
        held = [e for e in self.entries() if drive_key in e.locations]
        if not held and drive_key not in self._drives:
            return None
        return held
