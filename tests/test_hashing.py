import hashlib
import os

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
