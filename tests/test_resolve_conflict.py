import contextlib

import pytest

from lab_storage import hashing as hs
from lab_storage import transfer as tr


def _tree(root, files):
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def _pair(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"m.json": b"source", "data.bin": b"same"})
    _tree(dst, {"m.json": b"destination", "data.bin": b"same"})
    return src, dst


def _conflict(src, dst):
    """What the user saw: the ConflictError a move raised."""
    with pytest.raises(tr.ConflictError) as e:
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    return e.value.expected


def _aside(dst):
    return tr.fsutil.aside_path(dst)


def test_conflict_error_carries_both_hashes(tmp_path):
    src, dst = _pair(tmp_path)
    assert _conflict(src, dst) == (hs.tree_hash(src).hexdigest, hs.tree_hash(dst).hexdigest)


def test_keep_source_replaces_destination_then_deletes_source(tmp_path):
    src, dst = _pair(tmp_path)
    r = tr.resolve_conflict(src, dst, keep="source", expected=_conflict(src, dst))
    assert r.state == "moved" and not src.exists()
    assert (dst / "m.json").read_bytes() == b"source"
    assert not _aside(dst).exists()


def test_keep_destination_deletes_the_source_only(tmp_path):
    src, dst = _pair(tmp_path)
    r = tr.resolve_conflict(src, dst, keep="destination", expected=_conflict(src, dst))
    assert r.state == "already_present" and not src.exists()
    assert (dst / "m.json").read_bytes() == b"destination"


def test_keep_both_changes_nothing(tmp_path):
    src, dst = _pair(tmp_path)
    r = tr.resolve_conflict(src, dst, keep="both")
    assert r.state == "kept_both" and src.exists() and dst.exists()


def test_unknown_keep_is_rejected(tmp_path):
    src, dst = _pair(tmp_path)
    with pytest.raises(ValueError):
        tr.resolve_conflict(src, dst, keep="newest", expected=("a", "b"))


@pytest.mark.parametrize("keep", ["source", "destination"])
def test_expected_is_required_for_a_destructive_choice(tmp_path, keep):
    src, dst = _pair(tmp_path)
    with pytest.raises(ValueError, match="expected"):
        tr.resolve_conflict(src, dst, keep=keep)
    assert src.exists() and dst.exists()


@pytest.mark.parametrize("keep", ["source", "destination"])
def test_same_folder_is_refused(tmp_path, keep):
    src, _ = _pair(tmp_path)
    with pytest.raises(tr.Refused):
        tr.resolve_conflict(src, src, keep=keep, expected=("a", "b"))
    assert (src / "m.json").read_bytes() == b"source"


@pytest.mark.parametrize("keep", ["source", "destination"])
def test_guard_refusal_changes_nothing(tmp_path, keep):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)
    with pytest.raises(tr.Refused, match="protected"):
        tr.resolve_conflict(src, dst, keep=keep, expected=exp,
                            guard=lambda k: "protected: warm-start library")
    assert (src / "m.json").read_bytes() == b"source"
    assert (dst / "m.json").read_bytes() == b"destination"


def test_lock_wraps_the_resolution(tmp_path):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)
    events = []

    @contextlib.contextmanager
    def lock(key):
        events.append(("in", key))
        yield
        events.append(("out", key))

    tr.resolve_conflict(src, dst, keep="source", expected=exp, lock=lock)
    assert events == [("in", "run1"), ("out", "run1")]


def test_keep_source_failure_puts_the_old_destination_back(tmp_path, monkeypatch):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)

    def boom(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(tr, "copy_tree", boom)
    with pytest.raises(OSError):
        tr.resolve_conflict(src, dst, keep="source", expected=exp)
    assert (dst / "m.json").read_bytes() == b"destination"
    assert (src / "m.json").read_bytes() == b"source"
    assert not _aside(dst).exists()


def test_keep_source_recovers_from_a_crash_after_setting_the_old_copy_aside(tmp_path):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)
    dst.rename(_aside(dst))                              # an earlier attempt crashed here
    r = tr.resolve_conflict(src, dst, keep="source", expected=exp)
    assert r.state == "moved" and (dst / "m.json").read_bytes() == b"source"
    assert not _aside(dst).exists() and not src.exists()


def test_a_file_added_to_the_source_after_the_diff_is_never_deleted(tmp_path):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)
    (src / "new_after_diff.bin").write_bytes(b"unseen")
    with pytest.raises(tr.ConflictError):
        tr.resolve_conflict(src, dst, keep="destination", expected=exp)
    assert (src / "new_after_diff.bin").read_bytes() == b"unseen"


def test_an_emptied_destination_never_costs_the_source(tmp_path):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)
    for f in list(dst.iterdir()):
        f.unlink()
    with pytest.raises(tr.ConflictError):
        tr.resolve_conflict(src, dst, keep="destination", expected=exp)
    assert (src / "m.json").read_bytes() == b"source"


def test_keep_source_never_discards_a_destination_changed_after_the_diff(tmp_path):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)
    (dst / "added_on_drive.json").write_bytes(b"{}")
    with pytest.raises(tr.ConflictError):
        tr.resolve_conflict(src, dst, keep="source", expected=exp)
    assert (dst / "added_on_drive.json").exists() and (dst / "m.json").read_bytes() == b"destination"


def test_keep_destination_with_the_destination_gone_is_refused(tmp_path):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)
    tr.fsutil.remove_tree(dst)
    with pytest.raises(tr.Refused, match="gone"):
        tr.resolve_conflict(src, dst, keep="destination", expected=exp)
    assert (src / "m.json").exists()


def test_an_interrupted_keep_source_is_rolled_back_before_any_decision(tmp_path):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)
    # state after keep=source died with SourceChanged: old dst aside, partial new copy in dst,
    # and src gained late.bin
    dst.rename(_aside(dst))
    _tree(dst, {"m.json": b"source", "data.bin": b"same"})
    (src / "late.bin").write_bytes(b"late")
    with pytest.raises(tr.ConflictError):                 # src changed since the diff
        tr.resolve_conflict(src, dst, keep="destination", expected=exp)
    assert (src / "late.bin").exists() and (src / "m.json").read_bytes() == b"source"
    assert (dst / "m.json").read_bytes() == b"destination"   # the user's destination is back
    assert not _aside(dst).exists()


def test_an_aside_next_to_a_destination_with_unique_content_is_refused(tmp_path):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)
    dst.rename(_aside(dst))
    _tree(dst, {"only_here.bin": b"someone else's"})
    with pytest.raises(tr.Refused, match="replaced"):
        tr.resolve_conflict(src, dst, keep="source", expected=exp)
    assert (dst / "only_here.bin").exists() and _aside(dst).exists() and src.exists()


def test_find_leftovers_lists_owned_staging_and_asides_only(tmp_path):
    area = tmp_path / "d"
    ours_partial = tr.fsutil.partial_path(area / "run1")
    ours_aside = tr.fsutil.aside_path(area / "run2")
    _tree(ours_partial, {tr.JOURNAL_NAME: b""})                    # ours
    _tree(ours_aside, {"m.json": b"old"})                          # ours (aside)
    _tree(area / "run3.partial", {"x": b"theirs"})                # another tool's
    _tree(area / "run4", {"x": b"a dataset"})
    assert [p.name for p in tr.find_leftovers(area)] == [ours_partial.name, ours_aside.name]


def test_resolve_with_the_source_gone_is_refused(tmp_path):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)
    tr.fsutil.remove_tree(src)
    for keep in ("source", "destination"):
        with pytest.raises(tr.Refused, match="missing|not a folder"):
            tr.resolve_conflict(src, dst, keep=keep, expected=exp)
    assert (dst / "m.json").read_bytes() == b"destination"


def test_a_cancelled_keep_source_puts_the_old_destination_back(tmp_path):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)
    with pytest.raises(tr.Cancelled):
        tr.resolve_conflict(src, dst, keep="source", expected=exp, cancel=lambda: True,
                            free_bytes=1 << 30, appledouble=False)
    assert (dst / "m.json").read_bytes() == b"destination" and (src / "m.json").exists()


def test_keep_destination_takes_the_source_out_of_reach_before_committing(tmp_path):
    src, dst = _pair(tmp_path)
    exp = _conflict(src, dst)

    def commit(res):
        (src / "late.bin").write_bytes(b"late")

    with pytest.raises(OSError):
        tr.resolve_conflict(src, dst, keep="destination", expected=exp, on_committed=commit)
    assert (src / "m.json").read_bytes() == b"source"
