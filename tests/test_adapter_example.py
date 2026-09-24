"""The README's adapter pattern, executed end to end in a temp folder. If this test changes,
update the README snippet (and vice versa)."""
import contextlib

import pytest

from lab_storage import (Catalog, ConflictError, JobStore, ensure_marker, identify,
                         move_dataset, resolve_conflict)

NOW = "2026-09-24T12:00:00+00:00"


def test_the_documented_adapter_pattern(tmp_path):
    mount = tmp_path / "SSD"                     # stands in for /Volumes/<drive>
    mount.mkdir()
    catalog_path = tmp_path / "state" / "catalog.json"
    jobs = JobStore(tmp_path / "state" / "jobs.json")
    local = tmp_path / "outputs"
    (local / "run1").mkdir(parents=True)
    (local / "run1" / "summary.json").write_text("{}", encoding="utf-8")

    # 1. identify the drive (never writes), then adopt it for this tool (writes the marker)
    uuid_fn = lambda m: "C4C4E3AD-EF61-3299-ABEB-21EEFB8B0FC0"          # noqa: E731
    assert identify(mount, "SSD", uuid_fn=uuid_fn).legacy
    marker = ensure_marker(mount, "heatr", "HEATR-data", label="SSD", uuid_fn=uuid_fn)
    drive_id = marker["drive_id"]
    area = mount / "HEATR-data"

    locks: dict = {}

    @contextlib.contextmanager
    def key_lock(key):                           # the tool's own per-dataset lock
        yield locks.setdefault(key, object())

    def protected(key):                          # the tool's protected list
        return "protected: warm-start library" if key.startswith("fgm_calibrated") else None

    # 2. one offload: on_committed opens AND commits its own catalog transaction
    def record_for(key):
        def record(res):                         # open AND commit the transaction here
            with Catalog.transaction(catalog_path) as c:
                c.record_move(key, src_loc="local", dst_loc=drive_id, dst_label="SSD",
                              size_bytes=res.size_bytes, n_files=res.n_files,
                              content_hash=res.content_hash, now=NOW)
        return record

    def offload(key):
        return move_dataset(local / key, area / key, key=key, guard=protected, lock=key_lock,
                            on_committed=record_for(key), cancel=jobs.cancel_requested)

    jobs.start("move", ["run1"], now=NOW)
    r = offload("run1")
    jobs.update(items_done=1, now=NOW, persist=True)
    jobs.finish("done", now=NOW)
    assert r.state == "moved" and not (local / "run1").exists()
    assert Catalog(catalog_path).get("run1").locations == [drive_id]

    # 3. a conflict: the user sees the diff, then chooses; the choice is bound to that state
    (local / "run1").mkdir()
    (local / "run1" / "summary.json").write_text('{"edited": true}', encoding="utf-8")
    with pytest.raises(ConflictError) as e:
        offload("run1")
    res = resolve_conflict(local / "run1", area / "run1", keep="source",
                           expected=e.value.expected, key="run1",
                           on_committed=record_for("run1"))
    assert res.state == "moved" and (area / "run1" / "summary.json").read_text() == '{"edited": true}'
    assert Catalog(catalog_path).get("run1").locations == [drive_id]
