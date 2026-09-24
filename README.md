# lab-storage

Shared external-drive offload for the lab's tools (FLIR Research Interface, Vention printer
interface, HEATR). Pure Python (standard library + psutil); each tool keeps its own API routes,
UI and dataset format.

Install (pinned): `uv add "lab-storage @ git+https://github.com/mattlmccoy/lab-storage@v0.1.0"`

## Safety rules
- The source is deleted last: only after the copy is verified (streamed SHA-256, device flush,
  page-cache eviction then a no-cache re-read of EVERY file), renamed into place, the device
  flushed again, the source re-checked unchanged, and the tool's catalog update succeeded.
- A move refuses overlapping paths (same folder, a symlink alias, or one inside the other),
  datasets containing symlinks (exFAT cannot store them), and a `<name>.partial` staging folder
  it does not own. A source that changes during the move raises `SourceChanged`; both copies
  are kept and nothing is recorded.
- A destination that already holds the dataset with different content stops the item with a
  per-file diff (`ConflictError`). It is resolved explicitly with
  `resolve_conflict(keep=source|destination|both, expected=err.expected)`; the choice applies
  only if both copies still match what the user saw, and an interrupted earlier resolution is
  rolled back first. No overwrite.
- One marker per drive (`.lab-storage.json`), written only by write operations, never by a scan,
  never on a read-only mount; a corrupt marker is refused, never replaced.
- A tool folder on a drive with no marker is a legacy library and stays visible.
- AppleDouble `._*`, `.DS_Store`, `$RECYCLE.BIN`, `Thumbs.db`, `desktop.ini` and friends are
  never copied, hashed or listed; zarr dotfiles are kept. macOS still creates `._` sidecars on
  exFAT even for plain writes (it tags new files with `com.apple.provenance`); they are ignored.
- Free space is checked against the volume's allocation unit (exFAT SSDs often use 1 MiB),
  counting one unit per directory and, on exFAT/FAT under macOS, one per `._` sidecar. An
  unreadable allocation unit refuses the move rather than guessing.
- Cleanup only removes staging directories this library created (journal-owned);
  `find_leftovers(folder)` lists them for a UI.

## Integration notes for tools
- **Catalog:** change it only inside `with Catalog.transaction(path) as c:` (locked
  read-modify-write, durable save, nothing written if the body raises). A plain `Catalog(path)`
  is read-only. Transactions do not nest. Record a finished move with `record_move` (keeps every
  other location, e.g. an offline drive's copy). `on_drive()` returns `None` for a drive the
  catalog has never seen -- unknown is not empty.
- **Jobs:** keep the jobs file on a local disk. The store that calls `start()`/`resume()` owns
  the job (an OS lock) until `finish()`; every other store is an observer that can read and
  `request_cancel()`. Pass `cancel=store.cancel_requested` to `move_dataset`. Persist progress
  at each dataset boundary (`update(..., persist=True)`); a crashed job reads `interrupted`
  with the last persisted counts, and `cancel_requested=True` if a cancel was pending -- do not
  auto-resume such a job.
- **Drives:** `identify()` raises `MarkerError` for a corrupt marker -- catch it and still list
  the drive with an error state. It asks diskutil for the volume UUID on each call; cache it per
  mount. `.lab-storage.lock` stays on the drive permanently: never delete it or list it.

## Known limits (v0.1)
- Resuming an interrupted move re-reads (but does not rewrite) the data already copied, and the
  free-space check counts the whole dataset without crediting what the staging folder holds.
- Windows paths (cluster size via GetDiskFreeSpaceW, the msvcrt locks) are untested on a real
  Windows machine; page-cache eviction is unavailable there, so `verified_from_cache` is
  reported True.

## Modules
`drives`, `identity`, `hashing`, `transfer`, `catalog`, `jobs`, `fsutil`.

## Tests
`uv run --extra test pytest -q`. Real-drive test: `LAB_STORAGE_REAL_DRIVE="/Volumes/FLIR SSD" uv run --extra test pytest -q tests/test_real_drive.py`.
