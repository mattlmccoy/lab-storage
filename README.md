# lab-storage

Shared external-drive offload for the lab's tools (FLIR Research Interface, Vention printer
interface, HEATR). Pure Python 3.11+ (standard library + psutil); each tool keeps its own API
routes, UI and dataset format.

Install (pinned): `uv add "lab-storage @ git+https://github.com/mattlmccoy/lab-storage@v0.1.0"`
Adopting projects need `requires-python` with a floor of 3.11 or higher (uv resolves across the
whole range).

## Safety rules
- The source is deleted last. Before that: every file is copied with a streamed SHA-256, the
  device is flushed, each file is evicted from the page cache and re-read from the device and
  compared, the copy is renamed into place and flushed again; then the source is renamed out of
  reach (`.lab-storage-deleting.<name>`), re-checked unchanged, and the tool's catalog update
  (`on_committed`) runs. Only then is the source deleted.
- A move refuses, before copying: a source that is missing or not a real folder (e.g. an
  unplugged drive), or that could not be removed afterwards (a mount point, a read-only parent);
  overlapping paths (same folder, a symlink alias, one inside the other); datasets containing
  symlinks (exFAT cannot store them); names that differ only in case or Unicode normalization
  (exFAT cannot keep them apart); and a `.lab-storage-partial.<name>` staging folder it does not
  own.
- A source that changes before the commit raises `SourceChanged`: both copies are kept and
  nothing is recorded. A file deleted from the source mid-copy fails the move with an `OSError`
  and the same guarantee.
- A destination that already holds the dataset with different content stops the item with a
  per-file diff (`ConflictError`). Resolve it with
  `resolve_conflict(keep=source|destination|both, expected=err.expected)`: the choice applies
  only if both copies still match what the user saw, and an interrupted earlier resolution is
  rolled back first. `copy_tree` likewise never overwrites a differing file unless
  `overwrite=True`.
- If the copy is verified but the source is left over (`.lab-storage-deleting.<name>`), because
  its removal failed or the process died before or after the commit, `SourceNotRemoved`
  (`.committed` says whether `on_committed` ran) or a rerun's `Refused` names it. Finish with
  `finish_source_removal(leftover, dst, on_committed=record)`: it records the move (idempotent)
  and then deletes the leftover only if every file in it is byte-identical on the destination.
- Every staging folder is hidden (`.lab-storage-partial.<name>`, `.lab-storage-replaced.<name>`,
  `.lab-storage-deleting.<name>`), so tools that list non-dot folders never show one as a
  dataset, even before they upgrade. Another tool's `<name>.partial` is never touched or adopted.
- On Windows, a rename that fails because another process briefly holds a file open is retried
  (up to about 4 s); if the source still cannot be moved aside, the move is refused with "close the
  run in any viewer and retry" -- the verified copy is kept, nothing is recorded.
- One marker per drive (`.lab-storage.json`), written only by write operations, never by a scan,
  never on a read-only mount; a corrupt marker is refused, never replaced.
- A tool folder on a drive with no marker is a legacy library and stays visible.
- AppleDouble `._*`, `.DS_Store`, `$RECYCLE.BIN`, `Thumbs.db`, `desktop.ini` and friends are
  never copied, hashed or listed; zarr dotfiles are kept. macOS still creates `._` sidecars on
  exFAT even for plain writes (it tags new files with `com.apple.provenance`); they are ignored.
- Free space is checked against the volume's allocation unit (exFAT SSDs often use 1 MiB),
  counting one unit per directory and, on exFAT/FAT under macOS, one per `._` sidecar. An
  unreadable allocation unit refuses the move rather than guessing.
- Cleanup only removes staging this library created. `find_leftovers(folder)` lists journal-owned
  `.lab-storage-partial.<name>` staging, `.lab-storage-replaced.<name>` asides (the PREVIOUS
  destination from an interrupted keep=source) and `.lab-storage-deleting.<name>` sources whose
  removal did not finish.

## Adapter pattern (the tested example is `tests/test_adapter_example.py`)
```python
def offload(key):
    def record(res):          # runs after verify + durable flush, before the source is deleted
        with Catalog.transaction(catalog_path) as c:          # open AND commit it here
            c.record_move(key, src_loc="local", dst_loc=drive_id, dst_label=label,
                          size_bytes=res.size_bytes, n_files=res.n_files,
                          content_hash=res.content_hash, now=now())
    return move_dataset(local / key, area / key, key=key, guard=protected, lock=key_lock,
                        on_committed=record, cancel=jobs.cancel_requested)
```
- `on_committed` must open and commit its own `Catalog.transaction`; never call `move_dataset`
  while holding a transaction, and never take `lock(key)` inside one (transactions do not nest;
  a nested one fails at once with `CatalogError`).
- On `ConflictError e`, show `e.diff` to the user, then call
  `resolve_conflict(src, dst, keep=..., expected=e.expected, on_committed=record)` -- with the
  same catalog callback, or `keep="destination"` leaves a stale local location in the catalog.
- On `SourceNotRemoved e` (or a rerun refusing because of a `.lab-storage-deleting.<name>` leftover),
  call `finish_source_removal(e.remaining, dst, key=key, on_committed=record)` while holding the
  tool's own `lock(key)` (it takes no lock of its own).

## Integration notes for tools
- **Catalog:** a plain `Catalog(path)` is read-only; every change goes through
  `Catalog.transaction(path)` (locked read-modify-write, durable save, nothing written if the
  body raises; creates the folder on first use). `record_move` keeps every other location, e.g.
  an offline drive's copy. `on_drive()` returns `None` for a drive the catalog has never seen --
  unknown is not empty. The catalog is per machine: a drive's datasets are listed offline only
  on the machine that moved them.
- **Jobs:** keep the jobs file on a local disk. The store that calls `start()`/`resume()` owns
  the job (an OS lock) until `finish()`; every other store is an observer that can read and
  `request_cancel()`. A job whose owner crashed reads `interrupted` in any store, with the last
  persisted counts and `cancel_requested=True` if a cancel was pending -- do not auto-resume such
  a job. `start()` refuses to replace an interrupted job unless `discard_interrupted=True`.
  Persist progress at each dataset boundary (`update(..., persist=True)`).
- **Drives:** `identify()` raises `MarkerError` for a corrupt marker -- catch it and still list
  the drive with an error state. It asks diskutil for the volume UUID on each call; cache it per
  mount. `.lab-storage.lock` stays on the drive permanently: never delete it or list it.

## Errors
`Refused` (source intact, nothing recorded; usually nothing written, but a verified copy may remain
at the destination, which a rerun completes), `ConflictError`, `VerifyError` (copy removed, source
intact), `NotDurable` and `SourceChanged` (both copies kept, nothing recorded), `SourceNotRemoved`
(copy verified, source left over; see `.committed` and finish with `finish_source_removal`), `Cancelled` (partial kept, a rerun resumes it), `CatalogError`,
`JobError` / `JobBusy`, `MarkerError`, `SymlinkInDataset`. Other I/O failures during a move raise
`OSError` subclasses and leave the source intact.

## Known limits (v0.1)
- Resuming an interrupted move re-reads (but does not rewrite) the data already copied, and the
  free-space check counts the whole dataset without crediting what the staging folder holds.
- `cancel` and `on_progress` are not consulted during the final verify pass or while hashing a
  dataset that is already present on the destination.
- If a drive's mount point vanishes mid-session and its path is writable (e.g. Linux as root),
  the destination folder could be created on the system disk; check the drive is listed first.
- Windows paths (cluster size via GetDiskFreeSpaceW, the msvcrt locks) are untested on a real
  Windows machine; page-cache eviction is unavailable there, so `verified_from_cache` is
  reported True.
- On Windows a drive without a marker is keyed by its label (the volume serial differs from the
  macOS VolumeUUID of the same drive, which would flag a false clone); adopt it with
  ensure_marker to key it by drive_id.

## Modules
`drives`, `identity`, `hashing`, `transfer`, `catalog`, `jobs`, `fsutil`.

## Tests
`uv run --extra test pytest -q`. Real-drive test: `LAB_STORAGE_REAL_DRIVE="/Volumes/FLIR SSD" uv run --extra test pytest -q tests/test_real_drive.py`.
