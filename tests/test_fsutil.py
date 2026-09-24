import json
import os
from pathlib import Path

import pytest

from lab_storage import fsutil as fs


@pytest.mark.parametrize("name", ["._run1", ".DS_Store", ".Spotlight-V100", ".Trashes",
                                  ".fseventsd", "System Volume Information", "$RECYCLE.BIN"])
def test_os_metadata_is_junk(name):
    assert fs.is_junk(name)


@pytest.mark.parametrize("name", [".zarray", ".zattrs", ".zgroup", "summary.json", ".hidden_data"])
def test_real_data_is_not_junk(name):
    assert not fs.is_junk(name)


def test_staging_names_are_not_listable():
    assert fs.is_staging("run1.partial") and fs.is_staging("fields.npz.part")
    assert not fs.listable("run1.partial") and not fs.listable("._run1")
    assert fs.listable("run1")


def test_on_disk_bytes_rounds_up_to_the_allocation_unit():
    mib = 1 << 20
    assert fs.on_disk_bytes(0, mib) == 0
    assert fs.on_disk_bytes(1, mib) == mib
    assert fs.on_disk_bytes(mib, mib) == mib
    assert fs.on_disk_bytes(mib + 1, mib) == 2 * mib


def test_atomic_write_json_writes_utf8_and_leaves_no_temp(tmp_path):
    p = tmp_path / "sub" / "x.json"
    fs.atomic_write_json(p, {"label": "FLIR SSD", "µ": 1})
    assert json.loads(p.read_text(encoding="utf-8")) == {"label": "FLIR SSD", "µ": 1}
    assert [c.name for c in p.parent.iterdir()] == ["x.json"]


def test_remove_tree_removes_dir_and_its_appledouble_sibling(tmp_path):
    d = tmp_path / "run1"
    (d / "a").mkdir(parents=True)
    (d / "a" / "f.bin").write_bytes(b"x")
    (tmp_path / "._run1").write_bytes(b"appledouble")
    fs.remove_tree(d)
    assert not d.exists() and not (tmp_path / "._run1").exists()


def test_remove_tree_tolerates_files_vanishing_mid_walk(tmp_path, monkeypatch):
    d = tmp_path / "run1"
    d.mkdir()
    (d / "f").write_bytes(b"x")
    real = fs.shutil.rmtree
    calls = {"n": 0}

    def flaky(path, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise FileNotFoundError(2, "No such file or directory", str(d / "._f"))
        return real(path, *a, **k)

    monkeypatch.setattr(fs.shutil, "rmtree", flaky)
    fs.remove_tree(d)
    assert not d.exists() and calls["n"] == 2


def test_full_sync_accepts_a_file(tmp_path):
    f = tmp_path / "f.bin"
    f.write_bytes(b"x")
    fs.full_sync(f)                       # must not raise on the local volume


def test_casefold_collision_finds_a_name_differing_only_in_case(tmp_path):
    (tmp_path / "Run_A").mkdir()
    assert fs.casefold_collision(tmp_path, "run_a") == "Run_A"
    assert fs.casefold_collision(tmp_path, "Run_A") is None      # same name is not a collision
    assert fs.casefold_collision(tmp_path, "run_b") is None
    assert fs.casefold_collision(tmp_path / "missing", "x") is None
