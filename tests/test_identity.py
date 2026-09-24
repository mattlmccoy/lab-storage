import json
import os
import plistlib
import subprocess
import sys
import threading
import time
import types

import pytest

from lab_storage import identity as idn

UUID = "C4C4E3AD-EF61-3299-ABEB-21EEFB8B0FC0"


def test_no_marker_is_a_legacy_drive_keyed_by_volume_uuid(tmp_path):
    (tmp_path / "vpi-runs").mkdir()
    ident = idn.identify(tmp_path, "FLIR SSD", uuid_fn=lambda m: UUID)
    assert ident.legacy and ident.drive_id is None and ident.key == f"uuid:{UUID}"


def test_legacy_drive_without_uuid_is_keyed_by_label(tmp_path):
    ident = idn.identify(tmp_path, "FLIR SSD", uuid_fn=lambda m: None)
    assert ident.key == "label:FLIR SSD"


def test_identify_never_writes_to_the_drive(tmp_path):
    idn.identify(tmp_path, "FLIR SSD", uuid_fn=lambda m: UUID)
    assert list(tmp_path.iterdir()) == []


def test_ensure_marker_adopts_existing_folders_without_touching_them(tmp_path):
    (tmp_path / "FLIR-recordings").mkdir()
    (tmp_path / "FLIR-recordings" / "run").mkdir()
    m = idn.ensure_marker(tmp_path, "heatr", "HEATR-data", label="FLIR SSD",
                          uuid_fn=lambda m: UUID)
    assert m["schema"] == 1 and m["volume_uuid"] == UUID
    assert m["tools"] == {"heatr": {"folder": "HEATR-data"}}
    assert (tmp_path / "FLIR-recordings" / "run").is_dir()
    assert not (tmp_path / "._.lab-storage.json").exists()
    ident = idn.identify(tmp_path, "FLIR SSD", uuid_fn=lambda m: UUID)
    assert not ident.legacy and ident.key == m["drive_id"]


def test_second_tool_extends_the_marker_and_keeps_the_drive_id(tmp_path):
    a = idn.ensure_marker(tmp_path, "heatr", "HEATR-data", label="SSD", uuid_fn=lambda m: UUID)
    b = idn.ensure_marker(tmp_path, "flir", "FLIR-recordings", label="SSD", uuid_fn=lambda m: UUID)
    assert b["drive_id"] == a["drive_id"]
    assert set(b["tools"]) == {"heatr", "flir"}


def test_concurrent_writers_lose_no_update(tmp_path):
    tools = [f"tool{i}" for i in range(8)]
    ts = [threading.Thread(target=idn.ensure_marker,
                           args=(tmp_path, t, f"{t}-data"),
                           kwargs={"label": "SSD", "uuid_fn": lambda m: UUID}) for t in tools]
    [t.start() for t in ts]
    [t.join() for t in ts]
    m = idn.read_marker(tmp_path)
    assert set(m["tools"]) == set(tools)
    assert (tmp_path / idn.LOCK_NAME).exists()          # the lock file is permanent by design


def test_unparsable_marker_is_refused_never_regenerated(tmp_path):
    (tmp_path / idn.MARKER_NAME).write_text("{not json", encoding="utf-8")
    with pytest.raises(idn.MarkerError):
        idn.identify(tmp_path, "SSD", uuid_fn=lambda m: UUID)
    with pytest.raises(idn.MarkerError):
        idn.ensure_marker(tmp_path, "heatr", "HEATR-data", label="SSD", uuid_fn=lambda m: UUID)
    assert (tmp_path / idn.MARKER_NAME).read_text(encoding="utf-8") == "{not json"


def test_cloned_drive_is_flagged(tmp_path):
    idn.ensure_marker(tmp_path, "heatr", "HEATR-data", label="SSD", uuid_fn=lambda m: UUID)
    ident = idn.identify(tmp_path, "SSD", uuid_fn=lambda m: "11111111-2222-3333-4444-555555555555")
    assert ident.clone_suspect


def test_marker_is_not_written_on_a_read_only_mount(tmp_path, monkeypatch):
    monkeypatch.setattr(idn.fsutil, "is_read_only", lambda p: True)
    with pytest.raises(idn.MarkerError, match="read-only"):
        idn.ensure_marker(tmp_path, "heatr", "HEATR-data", label="SSD", uuid_fn=lambda m: UUID)


HOLDER = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "from lab_storage import identity\n"
    "with identity._locked(Path(sys.argv[1]), 5.0):\n"
    "    print('held', flush=True)\n"
    "    time.sleep(60)\n"
)


def test_a_held_lock_blocks_and_a_killed_holder_releases_it(tmp_path):
    proc = subprocess.Popen([sys.executable, "-c", HOLDER, str(tmp_path / idn.LOCK_NAME)],
                            stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "held"
        with pytest.raises(idn.MarkerError, match="timed out"):
            idn.ensure_marker(tmp_path, "heatr", "HEATR-data", label="SSD",
                              uuid_fn=lambda m: UUID, timeout=0.5)
        proc.kill()                                     # SIGKILL: no cleanup code runs
        proc.wait(timeout=10)
        t0 = time.monotonic()
        idn.ensure_marker(tmp_path, "heatr", "HEATR-data", label="SSD",
                          uuid_fn=lambda m: UUID, timeout=2.0)
        assert time.monotonic() - t0 < 1.0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_a_leftover_lock_file_without_a_holder_does_not_block_and_is_kept(tmp_path):
    lock = tmp_path / idn.LOCK_NAME
    lock.write_text("12345", encoding="utf-8")
    old = time.time() - 120
    os.utime(lock, (old, old))
    idn.ensure_marker(tmp_path, "heatr", "HEATR-data", label="SSD",
                      uuid_fn=lambda m: UUID, timeout=0.5)
    assert lock.exists()                                # never unlinked: no unlink race


def test_at_most_one_writer_is_inside_the_lock(tmp_path, monkeypatch):
    """Regression guard (passes before and after): 8 writers, peak concurrency must be 1."""
    inside, peak, guard = [0], [0], threading.Lock()
    real = idn.fsutil.atomic_write_json

    def spy(*a, **k):
        with guard:
            inside[0] += 1
            peak[0] = max(peak[0], inside[0])
        time.sleep(0.01)
        try:
            return real(*a, **k)
        finally:
            with guard:
                inside[0] -= 1

    monkeypatch.setattr(idn.fsutil, "atomic_write_json", spy)
    ts = [threading.Thread(target=idn.ensure_marker, args=(tmp_path, f"t{i}", f"t{i}-data"),
                           kwargs={"label": "SSD", "uuid_fn": lambda m: UUID}) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert peak[0] == 1
    assert set(idn.read_marker(tmp_path)["tools"]) == {f"t{i}" for i in range(8)}


@pytest.mark.parametrize("out", [
    b"<?xml version='1.0'?><plist><dict><key>VolumeUU",   # truncated
    plistlib.dumps(["not", "a", "dict"]),
    plistlib.dumps({"VolumeUUID": 5}),
    plistlib.dumps({"VolumeUUID": ""}),
    b"",
])
def test_volume_uuid_returns_none_for_any_bad_diskutil_output(out, monkeypatch):
    monkeypatch.setattr(idn.sys, "platform", "darwin")
    run = lambda *a, **k: types.SimpleNamespace(stdout=out)       # noqa: E731
    assert idn.volume_uuid("/Volumes/X", run=run) is None


def test_volume_uuid_reads_a_good_plist(monkeypatch):
    monkeypatch.setattr(idn.sys, "platform", "darwin")
    run = lambda *a, **k: types.SimpleNamespace(stdout=plistlib.dumps({"VolumeUUID": UUID}))  # noqa: E731
    assert idn.volume_uuid("/Volumes/X", run=run) == UUID


def test_invalid_utf8_marker_is_a_marker_error(tmp_path):
    (tmp_path / idn.MARKER_NAME).write_bytes(b"\xff\xfe{")
    with pytest.raises(idn.MarkerError):
        idn.read_marker(tmp_path)


def test_a_folder_in_place_of_the_marker_is_a_marker_error(tmp_path):
    (tmp_path / idn.MARKER_NAME).mkdir()
    with pytest.raises(idn.MarkerError):
        idn.read_marker(tmp_path)


def test_empty_drive_id_is_refused(tmp_path):
    (tmp_path / idn.MARKER_NAME).write_text(
        json.dumps({"schema": 1, "drive_id": "", "tools": {}}), encoding="utf-8")
    with pytest.raises(idn.MarkerError):
        idn.read_marker(tmp_path)


def test_a_marker_with_a_utf8_bom_parses(tmp_path):
    body = {"schema": 1, "drive_id": "0b5c8f5e-6f0e-4a55-9a1a-3c2f1d9e8b7a", "tools": {}}
    (tmp_path / idn.MARKER_NAME).write_bytes(b"\xef\xbb\xbf" + json.dumps(body).encode())
    assert idn.read_marker(tmp_path)["drive_id"] == body["drive_id"]


def test_missing_volume_uuid_is_filled_in_on_the_next_write(tmp_path):
    idn.ensure_marker(tmp_path, "flir", "FLIR-recordings", label="SSD", uuid_fn=lambda m: None)
    m = idn.ensure_marker(tmp_path, "heatr", "HEATR-data", label="SSD", uuid_fn=lambda m: UUID)
    assert m["volume_uuid"] == UUID


def test_a_failing_close_does_not_mask_the_original_error(tmp_path, monkeypatch):
    real_close = idn.os.close

    def close(fd):
        real_close(fd)
        raise OSError(5, "Input/output error (drive yanked)")

    monkeypatch.setattr(idn.os, "close", close)
    with pytest.raises(RuntimeError, match="inside"):
        with idn._locked(tmp_path / idn.LOCK_NAME, 1.0):
            raise RuntimeError("inside")
