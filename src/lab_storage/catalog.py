"""Where each dataset lives, so a dataset on an unplugged drive stays visible (offline) instead
of vanishing. content_hash is a snapshot from move time -- a hint, never truth: recompute it
from disk before any decision that depends on it."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .fsutil import atomic_write_json
from .hashing import nfc

SCHEMA = 1


class CatalogError(RuntimeError):
    """The catalog file cannot be read safely; it is never overwritten."""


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
    def __init__(self, path: Path):
        self.path = Path(path)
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
                    self._entries[_k(entry.key)] = entry
                self._drives = dict(data.get("drives", {}))
            except (TypeError, ValueError, AttributeError) as e:
                raise CatalogError(f"{self.path}: malformed entry ({e}); not overwriting it") from e

    def save(self) -> None:
        atomic_write_json(self.path, {
            "schema": SCHEMA,
            "entries": [asdict(e) for e in sorted(self._entries.values(), key=lambda e: e.key)],
            "drives": self._drives}, durable=True)   # the move deletes the source right after

    def get(self, key: str) -> Entry | None:
        return self._entries.get(_k(key))

    def entries(self) -> list[Entry]:
        return sorted(self._entries.values(), key=lambda e: e.key)

    def record(self, key: str, *, locations: list, drive_labels: dict | None = None,
               size_bytes: int, n_files: int, content_hash: str, now: str) -> Entry:
        e = Entry(key=key, locations=list(dict.fromkeys(locations)),
                  drive_labels=dict(drive_labels or {}), size_bytes=size_bytes,
                  n_files=n_files, content_hash=content_hash, moved_at=now, last_seen_at=now)
        self._entries[_k(key)] = e
        return e

    def add_location(self, key: str, loc: str, *, label: str | None = None, now: str) -> None:
        e = self._entries[_k(key)]
        if loc not in e.locations:
            e.locations.append(loc)
        if label:
            e.drive_labels[loc] = label
        e.last_seen_at = now

    def remove_location(self, key: str, loc: str, *, now: str) -> None:
        e = self._entries[_k(key)]
        e.locations = [x for x in e.locations if x != loc]
        e.drive_labels.pop(loc, None)
        e.last_seen_at = now

    def forget(self, key: str) -> None:
        self._entries.pop(_k(key), None)

    def note_drive(self, drive_key: str, *, label: str, mount: str, now: str) -> None:
        self._drives[drive_key] = {"label": label, "last_mount": mount, "last_seen_at": now}

    def drives(self) -> dict:
        return dict(self._drives)

    def rekey_drive(self, old: str, new: str) -> None:
        if old in self._drives:
            self._drives[new] = self._drives.pop(old)
        for e in self._entries.values():
            e.locations = list(dict.fromkeys(new if x == old else x for x in e.locations))
            if old in e.drive_labels:
                e.drive_labels[new] = e.drive_labels.pop(old)

    def on_drive(self, drive_key: str) -> list[Entry]:
        return [e for e in self.entries() if drive_key in e.locations]
