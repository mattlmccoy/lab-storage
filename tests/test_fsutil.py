import errno
import json
import os
import stat
import sys
import tempfile as _tempfile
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


def test_casefold_collision_finds_a_name_differing_only_in_case(tmp_path):
    (tmp_path / "Run_A").mkdir()
    assert fs.casefold_collision(tmp_path, "run_a") == "Run_A"
    assert fs.casefold_collision(tmp_path, "Run_A") is None      # same name is not a collision
    assert fs.casefold_collision(tmp_path, "run_b") is None
    assert fs.casefold_collision(tmp_path / "missing", "x") is None


@pytest.mark.parametrize("name", ["Thumbs.db", "THUMBS.DB", "desktop.ini", "Desktop.INI"])
def test_windows_explorer_files_are_junk_in_any_case(name):
    assert fs.is_junk(name)


def test_on_disk_bytes_rejects_a_nonpositive_unit():
    with pytest.raises(ValueError):
        fs.on_disk_bytes(10, 0)


def test_space_needed_counts_directories_and_appledouble_sidecars():
    mib = 1 << 20
    sizes = [1] * 10                                     # 10 one-byte files
    plain = fs.space_needed(sizes, n_dirs=2, alloc_unit=mib, appledouble=False)
    assert plain == int((10 + 2) * mib * 1.05)           # files + one unit per directory
    fat = fs.space_needed(sizes, n_dirs=2, alloc_unit=mib, appledouble=True)
    assert fat == int((10 + 2 + (10 + 2)) * mib * 1.05)  # + a ._ sidecar per file and dir


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes; Windows only has a read-only bit")
def test_atomic_write_json_keeps_the_existing_mode(tmp_path):
    p = tmp_path / "shared.json"
    p.write_text("{}", encoding="utf-8")
    p.chmod(0o644)
    fs.atomic_write_json(p, {"a": 1})
    assert stat.S_IMODE(p.stat().st_mode) == 0o644


def test_atomic_write_json_new_file_is_world_readable(tmp_path):
    p = tmp_path / "new.json"
    fs.atomic_write_json(p, {"a": 1})
    assert stat.S_IMODE(p.stat().st_mode) & 0o044 == 0o044


def test_atomic_write_json_temp_file_is_a_staging_name(tmp_path, monkeypatch):
    seen = []
    real = _tempfile.mkstemp

    def spy(*a, **k):
        fd, name = real(*a, **k)
        seen.append(name)
        return fd, name

    monkeypatch.setattr(fs.tempfile, "mkstemp", spy)
    fs.atomic_write_json(tmp_path / "x.json", {"a": 1}, durable=True)
    assert seen and fs.is_staging(os.path.basename(seen[0]))


def test_remove_tree_refuses_a_mount_point_and_dot_paths(tmp_path, monkeypatch):
    d = tmp_path / "vol"
    d.mkdir()
    monkeypatch.setattr(fs.os.path, "ismount", lambda p: str(p) == str(d))
    with pytest.raises(ValueError):
        fs.remove_tree(d)
    with pytest.raises(ValueError):
        fs.remove_tree(Path("."))
    assert d.exists()


def test_remove_tree_missing_path(tmp_path):
    (tmp_path / "._gone").write_bytes(b"ad")
    fs.remove_tree(tmp_path / "gone")                       # missing_ok default: no-op
    assert (tmp_path / "._gone").exists()                   # stray sibling NOT touched
    with pytest.raises(FileNotFoundError):
        fs.remove_tree(tmp_path / "gone", missing_ok=False)


def test_remove_tree_persistent_failure_raises_with_the_cause(tmp_path, monkeypatch):
    d = tmp_path / "run1"
    d.mkdir()

    def always(path, *a, **k):
        raise FileNotFoundError(2, "No such file or directory", str(d / "._x"))

    monkeypatch.setattr(fs.shutil, "rmtree", always)
    monkeypatch.setattr(fs.time, "sleep", lambda s: None)
    with pytest.raises(OSError) as e:
        fs.remove_tree(d)
    assert e.value.errno == errno.ENOTEMPTY
    assert isinstance(e.value.__cause__, FileNotFoundError)


def test_remove_tree_passes_permission_errors_through(tmp_path, monkeypatch):
    d = tmp_path / "run1"
    d.mkdir()

    def denied(path, *a, **k):
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(fs.shutil, "rmtree", denied)
    with pytest.raises(PermissionError):
        fs.remove_tree(d)


def test_flush_paths_fsyncs_every_file_then_flushes_the_device(tmp_path, monkeypatch):
    a, b = tmp_path / "a.bin", tmp_path / "sub" / "b.bin"
    b.parent.mkdir()
    a.write_bytes(b"1")
    b.write_bytes(b"2")
    fsynced = []
    real_fsync = fs.os.fsync
    monkeypatch.setattr(fs.os, "fsync", lambda fd: (fsynced.append(fd), real_fsync(fd))[1])
    strong = fs.flush_paths([a, b, b.parent])
    assert len(fsynced) >= 2                      # both files (dirs may add more)
    if sys.platform == "darwin":
        assert strong is True


def test_flush_paths_directory_only_still_flushes_the_device(tmp_path):
    d = tmp_path / "run1"
    d.mkdir()
    strong = fs.flush_paths([d, tmp_path])
    if sys.platform == "darwin":
        assert strong is True                     # F_FULLFSYNC on a directory descriptor


def test_flush_paths_empty_is_a_no_op():
    assert fs.flush_paths([]) is False


def test_flush_paths_raises_for_a_missing_path(tmp_path):
    with pytest.raises(FileNotFoundError):
        fs.flush_paths([tmp_path / "missing"])


def test_is_read_only_raises_for_a_missing_path(tmp_path):
    with pytest.raises(FileNotFoundError):
        fs.is_read_only(tmp_path / "missing")


def test_staging_names_are_hidden_and_never_look_like_appledouble(tmp_path):
    for ds in (tmp_path / "run1", tmp_path / "_archive"):
        for p in (fs.partial_path(ds), fs.aside_path(ds), fs.deleting_path(ds)):
            assert p.parent == ds.parent
            assert p.name.startswith(".lab-storage-") and not p.name.startswith("._")
            assert fs.is_staging(p.name) and not fs.listable(p.name) and not fs.is_junk(p.name)
    assert fs.staging_of(fs.deleting_path(tmp_path / "run1").name) == ("deleting", "run1")
    assert fs.staging_of(".lab-storage-journal") is None
    assert fs.is_staging("run1.partial")                   # other tools' partials stay hidden


def test_replace_retries_a_briefly_held_file_on_windows(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    real, calls = fs.os.replace, {"n": 0}

    def held_twice(s, d):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError(13, "The process cannot access the file", str(s))
        return real(s, d)

    monkeypatch.setattr(fs.os, "replace", held_twice)
    monkeypatch.setattr(fs, "_ON_WINDOWS", True)
    monkeypatch.setattr(fs, "_RETRY_DELAYS", (0, 0, 0))
    fs.replace(a, b)
    assert b.is_dir() and calls["n"] == 3


def test_replace_does_not_retry_elsewhere(tmp_path, monkeypatch):
    def held(s, d):
        raise PermissionError(13, "denied", str(s))

    monkeypatch.setattr(fs.os, "replace", held)
    monkeypatch.setattr(fs, "_ON_WINDOWS", False)
    with pytest.raises(PermissionError):
        fs.replace(tmp_path / "a", tmp_path / "b")


def test_remove_tree_survives_any_number_of_vanishing_sidecars(tmp_path, monkeypatch):
    """exFAT under macOS deletes ._<name> together with <name>, so rmtree finds sidecars it
    listed already gone. Measured on the FLIR SSD: 5 folders exhausted the old retry loop."""
    d = tmp_path / "run"
    for i in range(12):
        (d / f"sub{i}").mkdir(parents=True)
        (d / f"sub{i}" / "f.bin").write_bytes(b"x")
        (d / f"sub{i}" / "._f.bin").write_bytes(b"ad")
    real_unlink = os.unlink

    def vanished_sidecar(path, *a, **k):
        real_unlink(path, *a, **k)
        if os.path.basename(str(path)).startswith("._"):
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(path))

    monkeypatch.setattr(os, "unlink", vanished_sidecar)
    fs.remove_tree(d)
    assert not d.exists()
