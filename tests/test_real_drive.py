"""Opt-in integration test against a REAL external drive (e.g. the FLIR SSD).
Set LAB_STORAGE_REAL_DRIVE to its mount point. It writes a uniquely named folder, moves a small
dataset there and back, checks it is byte-identical (AppleDouble sidecars ignored), that on
macOS the verify read the device and the device flush was confirmed, and that no staging files
remain; then removes its folder. It never writes the shared marker file."""
import os
import sys
import uuid
from pathlib import Path

import pytest

from lab_storage import fsutil
from lab_storage import hashing as hs
from lab_storage import transfer as tr

MOUNT = os.environ.get("LAB_STORAGE_REAL_DRIVE")
pytestmark = pytest.mark.skipif(not MOUNT, reason="set LAB_STORAGE_REAL_DRIVE to run")


def test_round_trip_on_a_real_drive(tmp_path):
    marker = Path(MOUNT) / ".lab-storage.json"
    had_marker = marker.exists()
    area = Path(MOUNT) / f"lab-storage-selftest-{uuid.uuid4().hex[:8]}"
    src = tmp_path / "local" / "run1"
    for i in range(50):
        p = src / f"d{i % 5}" / f"f{i}.bin"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(os.urandom(1000 + i))
    (src / "z").mkdir()
    (src / "z" / ".zarray").write_bytes(b"{}")
    (src / "empty").mkdir()
    before = hs.tree_hash(src).hexdigest
    try:
        r = tr.move_dataset(src, area / "run1")
        assert r.state == "moved" and not src.exists() and r.content_hash == before
        if sys.platform == "darwin":
            assert r.device_flushed is True and r.copy.verified_from_cache is False
        # macOS may add ._ sidecars on exFAT (com.apple.provenance); they must not matter:
        assert hs.tree_hash(area / "run1", nocache=True).hexdigest == before
        assert (area / "run1" / "empty").is_dir()
        back = tr.move_dataset(area / "run1", src)
        assert back.state == "moved" and hs.tree_hash(src).hexdigest == before
        assert (src / "empty").is_dir()
        assert not [p for p in area.rglob("*") if fsutil.is_staging(p.name)]
    finally:
        if area.exists():
            from lab_storage.fsutil import remove_tree
            remove_tree(area)
    assert marker.exists() == had_marker            # the shared marker was never written
