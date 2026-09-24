import contextlib

import pytest

from lab_storage import transfer as tr


def _tree(root, files):
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def _pair(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"m.json": b"source"})
    _tree(dst, {"m.json": b"destination"})
    return src, dst


def _aside(dst):
    return dst.with_name(dst.name + tr.REPLACED_SUFFIX + tr.fsutil.PARTIAL_SUFFIX)


def test_keep_source_replaces_destination_then_deletes_source(tmp_path):
    src, dst = _pair(tmp_path)
    r = tr.resolve_conflict(src, dst, keep="source")
    assert r.state == "moved" and not src.exists()
    assert (dst / "m.json").read_bytes() == b"source"
    assert not _aside(dst).exists()


def test_keep_destination_deletes_the_source_only(tmp_path):
    src, dst = _pair(tmp_path)
    r = tr.resolve_conflict(src, dst, keep="destination")
    assert r.state == "already_present" and not src.exists()
    assert (dst / "m.json").read_bytes() == b"destination"


def test_keep_both_changes_nothing(tmp_path):
    src, dst = _pair(tmp_path)
    r = tr.resolve_conflict(src, dst, keep="both")
    assert r.state == "kept_both" and src.exists() and dst.exists()


def test_unknown_keep_is_rejected(tmp_path):
    src, dst = _pair(tmp_path)
    with pytest.raises(ValueError):
        tr.resolve_conflict(src, dst, keep="newest")


@pytest.mark.parametrize("keep", ["source", "destination"])
def test_same_folder_is_refused(tmp_path, keep):
    src, _ = _pair(tmp_path)
    with pytest.raises(tr.Refused):
        tr.resolve_conflict(src, src, keep=keep)
    assert (src / "m.json").read_bytes() == b"source"


@pytest.mark.parametrize("keep", ["source", "destination"])
def test_guard_refusal_changes_nothing(tmp_path, keep):
    src, dst = _pair(tmp_path)
    with pytest.raises(tr.Refused, match="protected"):
        tr.resolve_conflict(src, dst, keep=keep, guard=lambda k: "protected: warm-start library")
    assert (src / "m.json").read_bytes() == b"source"
    assert (dst / "m.json").read_bytes() == b"destination"


def test_lock_wraps_the_resolution(tmp_path):
    src, dst = _pair(tmp_path)
    events = []

    @contextlib.contextmanager
    def lock(key):
        events.append(("in", key))
        yield
        events.append(("out", key))

    tr.resolve_conflict(src, dst, keep="source", lock=lock)
    assert events == [("in", "run1"), ("out", "run1")]


def test_keep_source_failure_puts_the_old_destination_back(tmp_path, monkeypatch):
    src, dst = _pair(tmp_path)

    def boom(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(tr, "copy_tree", boom)
    with pytest.raises(OSError):
        tr.resolve_conflict(src, dst, keep="source")
    assert (dst / "m.json").read_bytes() == b"destination"
    assert (src / "m.json").read_bytes() == b"source"
    assert not _aside(dst).exists()


def test_keep_source_recovers_from_a_crash_after_setting_the_old_copy_aside(tmp_path):
    src, dst = _pair(tmp_path)
    dst.rename(_aside(dst))                              # an earlier attempt crashed here
    r = tr.resolve_conflict(src, dst, keep="source")
    assert r.state == "moved" and (dst / "m.json").read_bytes() == b"source"
    assert not _aside(dst).exists() and not src.exists()
