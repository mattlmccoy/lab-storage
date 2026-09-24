import json

import pytest

from lab_storage.catalog import Catalog, CatalogError

T0, T1 = "2026-09-23T20:00:00+00:00", "2026-09-23T21:00:00+00:00"


def test_record_and_reload_round_trip(tmp_path):
    p = tmp_path / "catalog.json"
    c = Catalog(p)
    c.record("runs/circle/r1", locations=["drv-1"], drive_labels={"drv-1": "FLIR SSD"},
             size_bytes=10, n_files=2, content_hash="ab", now=T0)
    c.save()
    e = Catalog(p).get("runs/circle/r1")
    assert e.locations == ["drv-1"] and e.drive_labels == {"drv-1": "FLIR SSD"}
    assert e.moved_at == T0 and e.content_hash == "ab"


def test_keys_are_case_and_normalization_insensitive(tmp_path):
    c = Catalog(tmp_path / "c.json")
    c.record("Runs/A", locations=["local"], size_bytes=1, n_files=1, content_hash="x", now=T0)
    assert c.get("runs/a").key == "Runs/A"
    c.record("runs/café", locations=["local"], size_bytes=1, n_files=1,
             content_hash="y", now=T0)                              # NFC, as APFS keeps it
    assert c.get("runs/café").content_hash == "y"             # NFD, as exFAT lists it


def test_locations_can_hold_both_copies(tmp_path):
    c = Catalog(tmp_path / "c.json")
    c.record("k", locations=["local"], size_bytes=1, n_files=1, content_hash="x", now=T0)
    c.add_location("k", "drv-1", label="FLIR SSD", now=T1)
    assert c.get("k").locations == ["local", "drv-1"]
    c.remove_location("k", "local", now=T1)
    assert c.get("k").locations == ["drv-1"]


def test_rekey_drive_moves_legacy_identity_to_the_marker_id(tmp_path):
    c = Catalog(tmp_path / "c.json")
    c.note_drive("uuid:C4C4", label="FLIR SSD", mount="/Volumes/FLIR SSD", now=T0)
    c.record("k", locations=["uuid:C4C4"], drive_labels={"uuid:C4C4": "FLIR SSD"},
             size_bytes=1, n_files=1, content_hash="x", now=T0)
    c.rekey_drive("uuid:C4C4", "drv-1")
    assert c.get("k").locations == ["drv-1"] and c.get("k").drive_labels == {"drv-1": "FLIR SSD"}
    assert "drv-1" in c.drives() and "uuid:C4C4" not in c.drives()


def test_rekey_never_duplicates_a_location(tmp_path):
    c = Catalog(tmp_path / "c.json")
    c.record("k", locations=["uuid:C4C4", "drv-1"], size_bytes=1, n_files=1,
             content_hash="x", now=T0)
    c.rekey_drive("uuid:C4C4", "drv-1")
    assert c.get("k").locations == ["drv-1"]


def test_on_drive_lists_what_an_offline_drive_holds(tmp_path):
    c = Catalog(tmp_path / "c.json")
    c.record("a", locations=["drv-1"], size_bytes=1, n_files=1, content_hash="x", now=T0)
    c.record("b", locations=["local"], size_bytes=1, n_files=1, content_hash="y", now=T0)
    assert [e.key for e in c.on_drive("drv-1")] == ["a"]


@pytest.mark.parametrize("body", [
    json.dumps({"schema": 99}),
    "{not json",
    json.dumps({"schema": 1, "entries": [{"key": "k", "locations": [], "surprise": 1}]}),
    json.dumps([1, 2]),
])
def test_an_unreadable_catalog_is_refused_with_catalog_error(tmp_path, body):
    p = tmp_path / "c.json"
    p.write_text(body, encoding="utf-8")
    with pytest.raises(CatalogError):
        Catalog(p)
    assert p.read_text(encoding="utf-8") == body                   # never overwritten


def test_save_is_durable(tmp_path, monkeypatch):
    seen = {}
    import lab_storage.catalog as cat
    real = cat.atomic_write_json
    monkeypatch.setattr(cat, "atomic_write_json",
                        lambda path, data, **k: (seen.update(k), real(path, data, **k))[1])
    c = Catalog(tmp_path / "c.json")
    c.record("k", locations=["local"], size_bytes=1, n_files=1, content_hash="x", now=T0)
    c.save()
    assert seen.get("durable") is True           # written just before a source is deleted
