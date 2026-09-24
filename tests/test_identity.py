import json
import threading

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
    assert not (tmp_path / idn.LOCK_NAME).exists()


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
