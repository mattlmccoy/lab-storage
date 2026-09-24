import hashlib
import os
import sys

import pytest

from lab_storage import hashing as hs


def _tree(root, files):
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def test_iter_files_skips_junk_but_keeps_zarr_dotfiles(tmp_path):
    _tree(tmp_path, {"a.json": b"1", "z/.zarray": b"{}", "._a.json": b"ad", ".DS_Store": b"x",
                     "sub/._b": b"ad", "sub/b.npz": b"2"})
    assert hs.iter_files(tmp_path) == ["a.json", "sub/b.npz", "z/.zarray"]


def test_hash_file_matches_hashlib(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(os.urandom(5 * 1024 * 1024 + 7))
    digest, bypassed = hs.hash_file(p, nocache=True)
    assert digest == hashlib.sha256(p.read_bytes()).hexdigest()
    assert isinstance(bypassed, bool)


def test_tree_hash_ignores_appledouble_and_is_order_free(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _tree(a, {"x": b"1", "y/z": b"2"})
    _tree(b, {"y/z": b"2", "x": b"1", "._x": b"sidecar"})
    ha, hb = hs.tree_hash(a), hs.tree_hash(b)
    assert ha.hexdigest == hb.hexdigest and ha.n_files == 2 and ha.size_bytes == 2


def test_diff_trees_reports_per_file_and_flags_sidecar_only(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _tree(a, {"data.npz": b"same", "metadata.json": b"{\"n\":1}", "only_a": b"1"})
    _tree(b, {"data.npz": b"same", "metadata.json": b"{\"n\":2}", "only_b": b"1"})
    d = hs.diff_trees(hs.tree_hash(a), hs.tree_hash(b), mutable_paths=("metadata.json",))
    assert d.differ == ["metadata.json"] and d.only_a == ["only_a"] and d.only_b == ["only_b"]
    assert not d.sidecar_only                       # extra files are a data difference
    d2 = hs.diff_trees(hs.tree_hash(a), hs.tree_hash(a), mutable_paths=())
    assert d2.identical


def test_sidecar_only_difference(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _tree(a, {"data.npz": b"same", "labels.json": b"[]"})
    _tree(b, {"data.npz": b"same", "labels.json": b"[\"star\"]"})
    d = hs.diff_trees(hs.tree_hash(a), hs.tree_hash(b), mutable_paths=("labels.json",))
    assert d.sidecar_only and not d.identical


def test_nfc_and_nfd_names_hash_the_same(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _tree(a, {"café.txt": b"x"})            # NFC, as APFS keeps it
    _tree(b, {"café.txt": b"x"})           # NFD, as exFAT lists it
    ha, hb = hs.tree_hash(a), hs.tree_hash(b)
    assert ha.hexdigest == hb.hexdigest
    assert list(ha.files) == ["café.txt"] and list(hb.files) == ["café.txt"]


def test_symlinked_directory_is_reported(tmp_path):
    _tree(tmp_path / "ds", {"a": b"1"})
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "ds" / "linked").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(hs.SymlinkInDataset) as e:
        hs.iter_files(tmp_path / "ds")
    assert e.value.paths == ["linked"]


def test_symlinked_and_dangling_files_are_reported(tmp_path):
    _tree(tmp_path / "ds", {"a": b"1"})
    (tmp_path / "ds" / "f").symlink_to(tmp_path / "ds" / "a")
    (tmp_path / "ds" / "dead").symlink_to(tmp_path / "missing")
    with pytest.raises(hs.SymlinkInDataset) as e:
        hs.tree_hash(tmp_path / "ds")
    assert e.value.paths == ["dead", "f"]


def test_mutable_file_present_on_one_side_only_is_sidecar_only(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _tree(a, {"data.npz": b"same"})
    _tree(b, {"data.npz": b"same", "labels.json": b"[\"star\"]"})
    d = hs.diff_trees(hs.tree_hash(a), hs.tree_hash(b), mutable_paths=("labels.json",))
    assert d.only_b == ["labels.json"] and d.sidecar_only and not d.identical


def test_from_files_reproduces_the_tree_digest(tmp_path):
    _tree(tmp_path, {"x": b"1", "y/z": b"22", "café": b"333"})
    th = hs.tree_hash(tmp_path)
    again = hs.TreeHash.from_files(th.files)
    assert again.hexdigest == th.hexdigest
    assert (again.n_files, again.size_bytes) == (3, 6)


@pytest.mark.skipif(sys.platform != "darwin", reason="F_NOCACHE is macOS-only")
def test_tree_hash_records_no_cache_mode(tmp_path):
    _tree(tmp_path, {"x": b"1"})
    assert hs.tree_hash(tmp_path, nocache=True).bypassed is True
    assert hs.tree_hash(tmp_path).bypassed is False


def test_evict_keeps_the_content_and_reports_whether_it_ran(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"abc" * 1000)
    before = hs.hash_file(p)[0]
    ran = hs.evict(p)
    assert hs.hash_file(p, nocache=True)[0] == before
    if sys.platform == "darwin" or hasattr(os, "posix_fadvise"):
        assert ran is True
    (tmp_path / "empty").write_bytes(b"")
    hs.evict(tmp_path / "empty")                     # zero-length: no mmap, no error


def test_a_nocache_hash_evicts_the_file_first(tmp_path, monkeypatch):
    p = tmp_path / "f"
    p.write_bytes(b"x" * 10)
    calls = []
    real = hs.evict
    monkeypatch.setattr(hs, "evict", lambda q: (calls.append(q), real(q))[1])
    hs.hash_file(p, nocache=True)
    hs.hash_file(p)                                   # cached read: no eviction
    assert calls == [p]
