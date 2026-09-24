import json
import threading
import time

import pytest

from lab_storage.catalog import Catalog, CatalogError

T0, T1 = "2026-09-23T20:00:00+00:00", "2026-09-23T21:00:00+00:00"


def _rec(c, key, locs, h="x", now=T0):
    return c.record(key, locations=locs, size_bytes=1, n_files=1, content_hash=h, now=now)


def _w(tmp_path):
    """Writable without the lock: unit tests of the in-memory logic only."""
    return Catalog(tmp_path / "c.json", _writable=True)


def test_record_and_reload_round_trip(tmp_path):
    p = tmp_path / "catalog.json"
    with Catalog.transaction(p) as c:
        c.record("runs/circle/r1", locations=["drv-1"], drive_labels={"drv-1": "FLIR SSD"},
                 size_bytes=10, n_files=2, content_hash="ab", now=T0)
    e = Catalog(p).get("runs/circle/r1")
    assert e.locations == ["drv-1"] and e.drive_labels == {"drv-1": "FLIR SSD"}
    assert e.moved_at == T0 and e.content_hash == "ab"


def test_a_catalog_opened_outside_a_transaction_is_read_only(tmp_path):
    c = Catalog(tmp_path / "c.json")
    for call in (lambda: _rec(c, "k", ["local"]),
                 lambda: c.record_move("k", src_loc="local", dst_loc="d", size_bytes=1,
                                       n_files=1, content_hash="h", now=T0),
                 lambda: c.note_drive("d", label="x", mount="/m", now=T0),
                 lambda: c.rekey_drive("a", "b"),
                 lambda: c.forget("k"),
                 c.save):
        with pytest.raises(CatalogError, match="transaction"):
            call()


def test_two_writers_never_lose_each_others_updates(tmp_path):
    p = tmp_path / "c.json"
    with Catalog.transaction(p) as job:
        _rec(job, "run_A", ["drv-1"])
    with Catalog.transaction(p) as gui:                 # a second, independent writer
        gui.note_drive("drv-1", label="FLIR SSD", mount="/Volumes/FLIR SSD", now=T1)
    c = Catalog(p)
    assert c.get("run_A") is not None and "drv-1" in c.drives()


def test_concurrent_transactions_serialize(tmp_path):
    p = tmp_path / "c.json"

    def add(i):
        with Catalog.transaction(p) as c:
            _rec(c, f"run{i}", ["drv-1"])

    ts = [threading.Thread(target=add, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert {e.key for e in Catalog(p).entries()} == {f"run{i}" for i in range(8)}


def test_a_failed_transaction_writes_nothing(tmp_path):
    p = tmp_path / "c.json"
    with Catalog.transaction(p) as c:
        _rec(c, "keep", ["local"])
    with pytest.raises(RuntimeError):
        with Catalog.transaction(p) as c:
            _rec(c, "lost", ["local"])
            raise RuntimeError("the move failed")
    assert Catalog(p).get("lost") is None and Catalog(p).get("keep") is not None


def test_keys_are_case_and_normalization_insensitive(tmp_path):
    c = _w(tmp_path)
    _rec(c, "Runs/A", ["local"])
    assert c.get("runs/a").key == "Runs/A"
    _rec(c, "runs/café", ["local"], h="y")                     # NFC, as APFS keeps it
    assert c.get("runs/café").content_hash == "y"             # NFD, as exFAT lists it


def test_record_refuses_an_existing_key_even_in_another_spelling(tmp_path):
    c = _w(tmp_path)
    _rec(c, "Run1", ["local"])
    with pytest.raises(CatalogError):
        _rec(c, "run1", ["drv-1"])
    with pytest.raises(CatalogError):
        _rec(c, "Run1", ["drv-1"])
    assert c.get("Run1").locations == ["local"]


def test_record_move_keeps_every_other_location(tmp_path):
    c = _w(tmp_path)
    _rec(c, "k", ["drv-A", "local"])
    e = c.record_move("k", src_loc="local", dst_loc="drv-B", dst_label="SSD B",
                      size_bytes=2, n_files=1, content_hash="new", now=T1)
    assert e.locations == ["drv-A", "drv-B"] and e.drive_labels["drv-B"] == "SSD B"
    assert e.content_hash == "new" and e.moved_at == T1


def test_record_move_registers_a_dataset_seen_for_the_first_time(tmp_path):
    c = _w(tmp_path)
    e = c.record_move("k", src_loc="local", dst_loc="drv-1", size_bytes=1, n_files=1,
                      content_hash="h", now=T0)
    assert e.locations == ["drv-1"]


def test_record_move_refuses_a_case_only_spelling_clash(tmp_path):
    c = _w(tmp_path)
    _rec(c, "Run1", ["local"])
    with pytest.raises(CatalogError):
        c.record_move("run1", src_loc="local", dst_loc="drv-1", size_bytes=1, n_files=1,
                      content_hash="h", now=T1)


def test_locations_can_hold_both_copies(tmp_path):
    c = _w(tmp_path)
    _rec(c, "k", ["local"])
    c.add_location("k", "drv-1", label="FLIR SSD", now=T1)
    assert c.get("k").locations == ["local", "drv-1"]
    c.remove_location("k", "local", now=T1)
    assert c.get("k").locations == ["drv-1"]


def test_location_changes_on_a_missing_key_or_the_last_location_are_refused(tmp_path):
    c = _w(tmp_path)
    with pytest.raises(CatalogError):
        c.add_location("missing", "drv-1", now=T0)
    with pytest.raises(CatalogError):
        c.remove_location("missing", "drv-1", now=T0)
    _rec(c, "k", ["drv-1"])
    with pytest.raises(CatalogError, match="forget"):
        c.remove_location("k", "drv-1", now=T1)
    assert c.get("k").locations == ["drv-1"]


def test_rekey_drive_moves_legacy_identity_to_the_marker_id(tmp_path):
    c = _w(tmp_path)
    c.note_drive("uuid:C4C4", label="FLIR SSD", mount="/Volumes/FLIR SSD", now=T0)
    c.record("k", locations=["uuid:C4C4"], drive_labels={"uuid:C4C4": "FLIR SSD"},
             size_bytes=1, n_files=1, content_hash="x", now=T0)
    c.rekey_drive("uuid:C4C4", "drv-1")
    assert c.get("k").locations == ["drv-1"] and c.get("k").drive_labels == {"drv-1": "FLIR SSD"}
    assert "drv-1" in c.drives() and "uuid:C4C4" not in c.drives()


def test_rekey_never_duplicates_a_location(tmp_path):
    c = _w(tmp_path)
    _rec(c, "k", ["uuid:C4C4", "drv-1"])
    c.rekey_drive("uuid:C4C4", "drv-1")
    assert c.get("k").locations == ["drv-1"]


def test_rekey_keeps_the_most_recently_seen_drive_note(tmp_path):
    c = _w(tmp_path)
    c.note_drive("uuid:C4C4", label="OLD", mount="/Volumes/OLD", now="2026-01-01T00:00:00+00:00")
    c.note_drive("drv-1", label="FLIR SSD", mount="/Volumes/FLIR SSD", now=T1)
    c.rekey_drive("uuid:C4C4", "drv-1")
    assert c.drives()["drv-1"]["label"] == "FLIR SSD"


def test_on_drive_distinguishes_unknown_from_empty(tmp_path):
    c = _w(tmp_path)
    c.note_drive("drv-1", label="FLIR SSD", mount="/Volumes/FLIR SSD", now=T0)
    c.note_drive("drv-2", label="Empty", mount="/Volumes/Empty", now=T0)
    _rec(c, "a", ["drv-1"])
    _rec(c, "b", ["local"], h="y")
    assert [e.key for e in c.on_drive("drv-1")] == ["a"]
    assert c.on_drive("drv-2") == []                   # known, holds nothing
    assert c.on_drive("drv-never-seen") is None        # unknown: not evidence of empty


@pytest.mark.parametrize("body", [
    json.dumps({"schema": 99}),
    "{not json",
    json.dumps({"schema": 1, "entries": [{"key": "k", "locations": [], "surprise": 1}]}),
    json.dumps([1, 2]),
    json.dumps({"schema": 1, "entries": [{"key": "Run1", "locations": ["a"]},
                                         {"key": "run1", "locations": ["b"]}]}),
])
def test_an_unreadable_catalog_is_refused_with_catalog_error(tmp_path, body):
    p = tmp_path / "c.json"
    p.write_text(body, encoding="utf-8")
    with pytest.raises(CatalogError):
        Catalog(p)
    with pytest.raises(CatalogError):
        with Catalog.transaction(p):
            pass
    assert p.read_text(encoding="utf-8") == body                   # never overwritten


def test_save_is_durable(tmp_path, monkeypatch):
    seen = {}
    import lab_storage.catalog as cat
    real = cat.atomic_write_json
    monkeypatch.setattr(cat, "atomic_write_json",
                        lambda path, data, **k: (seen.update(k), real(path, data, **k))[1])
    with Catalog.transaction(tmp_path / "c.json") as c:
        _rec(c, "k", ["local"])
    assert seen.get("durable") is True           # written just before a source is deleted


def test_an_error_inside_the_transaction_is_not_relabelled(tmp_path):
    from lab_storage.identity import MarkerError
    with pytest.raises(MarkerError):
        with Catalog.transaction(tmp_path / "c.json"):
            raise MarkerError("raised by the caller, e.g. ensure_marker")


def test_a_nested_transaction_fails_fast_with_a_clear_message(tmp_path):
    p = tmp_path / "c.json"
    t0 = time.monotonic()
    with Catalog.transaction(p):
        with pytest.raises(CatalogError, match="not reentrant"):
            with Catalog.transaction(p, timeout=5.0):
                pass
    assert time.monotonic() - t0 < 1.0


def test_a_first_transaction_creates_the_catalog_folder(tmp_path):
    p = tmp_path / "state" / "heatr" / "catalog.json"
    with Catalog.transaction(p) as c:
        _rec(c, "k", ["drv-1"])
    assert Catalog(p).get("k") is not None
