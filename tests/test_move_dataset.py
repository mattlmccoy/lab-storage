import contextlib
import os
import sys

import pytest

from lab_storage import hashing as hs
from lab_storage import transfer as tr


def _tree(root, files):
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def test_move_copies_commits_then_deletes_source_in_order(tmp_path):
    src, dst = tmp_path / "local" / "run1", tmp_path / "drive" / "run1"
    _tree(src, {"a": b"1" * 100, "b/c": b"2" * 200})
    before = hs.tree_hash(src).hexdigest
    order = []
    r = tr.move_dataset(src, dst, on_committed=lambda res: order.append(("commit", tr.fsutil.deleting_path(src).exists(), dst.exists())))
    assert order == [("commit", True, True)]          # the source still exists (renamed out of reach) when the catalog is recorded
    assert r.state == "moved" and r.content_hash == before
    assert not src.exists() and hs.tree_hash(dst).hexdigest == before
    assert not (dst / tr.JOURNAL_NAME).exists()
    assert not tr.fsutil.partial_path(dst).exists()


def test_guard_refusal_moves_nothing(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})
    with pytest.raises(tr.Refused, match="protected"):
        tr.move_dataset(src, dst, guard=lambda key: "protected: warm-start library")
    assert src.exists() and not dst.exists()


def test_lock_wraps_the_whole_move(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})
    events = []

    @contextlib.contextmanager
    def lock(key):
        events.append(("in", key))
        yield
        events.append(("out", key))

    tr.move_dataset(src, dst, lock=lock)
    assert events == [("in", "run1"), ("out", "run1")]


def test_not_enough_space_is_refused_using_the_allocation_unit(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {f"f{i}": b"x" for i in range(10)})          # 10 bytes of data
    with pytest.raises(tr.Refused, match="needs"):
        tr.move_dataset(src, dst, alloc_unit=1 << 20, free_bytes=5 << 20,
                        appledouble=False)                                    # needs ~11.5 MiB
    assert src.exists() and not dst.exists()


def test_space_check_counts_appledouble_sidecars_on_exfat(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {f"f{i}": b"x" for i in range(10)})          # 10 files, 1 directory
    # without sidecars: (10 files + 1 journal + 1 dir) MiB * 1.05 = 12.6 MiB fits in 13 MiB ...
    tr.move_dataset(src, dst, alloc_unit=1 << 20, free_bytes=13 << 20, appledouble=False)
    src2, dst2 = tmp_path / "l" / "run2", tmp_path / "d" / "run2"
    _tree(src2, {f"f{i}": b"x" for i in range(10)})
    # ... with a ._ sidecar per file, journal and directory it needs 24 MiB * 1.05: refused
    with pytest.raises(tr.Refused, match="needs"):
        tr.move_dataset(src2, dst2, alloc_unit=1 << 20, free_bytes=13 << 20, appledouble=True)
    assert src2.exists() and not dst2.exists()


def test_unconfirmed_device_flush_keeps_the_source_and_a_rerun_finishes(tmp_path, monkeypatch):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1" * 100})
    before = hs.tree_hash(src).hexdigest
    committed = []
    monkeypatch.setattr(tr, "STRICT_DURABILITY", True)
    monkeypatch.setattr(tr.fsutil, "flush_paths", lambda paths: False)
    with pytest.raises(tr.NotDurable):
        tr.move_dataset(src, dst, on_committed=committed.append)
    assert committed == [] and src.exists() and dst.exists()   # nothing recorded, nothing lost
    monkeypatch.undo()
    r = tr.move_dataset(src, dst, on_committed=committed.append)
    assert r.state == "already_present" and r.content_hash == before
    assert len(committed) == 1 and not src.exists()


def test_dataset_with_a_symlink_is_refused_before_anything_is_copied(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})
    (tmp_path / "elsewhere").mkdir()
    (src / "linked").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(tr.Refused, match="symlink"):
        tr.move_dataset(src, dst)
    assert (src / "linked").is_symlink() and (src / "a").exists()
    assert not dst.exists() and not tr.fsutil.partial_path(dst).exists()


def test_move_does_not_reread_the_destination_for_its_content_hash(tmp_path, monkeypatch):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1" * 100, "b/c": b"2" * 200})
    before = hs.tree_hash(src).hexdigest
    real = tr.hashing.tree_hash

    def no_dst_rehash(root, **k):
        assert tr.Path(root) != dst, "tree_hash(dst) re-reads the whole dataset from the drive"
        return real(root, **k)

    monkeypatch.setattr(tr.hashing, "tree_hash", no_dst_rehash)
    r = tr.move_dataset(src, dst)
    assert r.state == "moved" and r.content_hash == before


def test_a_failed_copy_removes_the_partial_but_a_cancel_keeps_it(tmp_path, monkeypatch):
    import errno
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1" * 100, "b": b"2" * 100})
    partial = tr.fsutil.partial_path(dst)
    real_copy = tr._copy_stream

    def full_disk(s, d):
        if s.name == "b":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copy(s, d)

    monkeypatch.setattr(tr, "_copy_stream", full_disk)
    with pytest.raises(OSError):
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert not partial.exists() and not dst.exists() and (src / "b").exists()
    monkeypatch.undo()
    with pytest.raises(tr.Cancelled):
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False, cancel=lambda: True)
    assert partial.is_dir() and (partial / tr.JOURNAL_NAME).exists()   # resumable
    r = tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert r.state == "moved" and not partial.exists() and not src.exists()


def test_unreadable_allocation_unit_refuses_the_move(tmp_path, monkeypatch):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})

    def boom(path):
        raise OSError("statvfs failed")

    monkeypatch.setattr("lab_storage.drives.alloc_unit", boom)
    with pytest.raises(tr.Refused, match="allocation unit"):
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert src.exists() and not dst.exists()


def test_identical_existing_destination_is_recorded_not_copied(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"same"})
    _tree(dst, {"a": b"same", "._a": b"sidecar"})
    r = tr.move_dataset(src, dst)
    assert r.state == "already_present" and not src.exists()


def test_different_existing_destination_stops_with_a_per_file_diff(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"data": b"same", "metadata.json": b"1"})
    _tree(dst, {"data": b"same", "metadata.json": b"2"})
    with pytest.raises(tr.ConflictError) as e:
        tr.move_dataset(src, dst, mutable_paths=("metadata.json",))
    assert e.value.diff.differ == ["metadata.json"] and e.value.diff.sidecar_only
    assert "already holds different content" in str(e.value)
    assert src.exists() and (dst / "metadata.json").read_bytes() == b"2"


def test_case_only_collision_is_refused(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})
    (tmp_path / "d" / "RUN1").mkdir(parents=True)
    with pytest.raises(tr.Refused, match="case"):
        tr.move_dataset(src, dst)


def test_failed_commit_keeps_the_source(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})

    def boom(res):
        raise RuntimeError("catalog write failed")

    with pytest.raises(RuntimeError):
        tr.move_dataset(src, dst, on_committed=boom)
    assert src.exists() and dst.exists()               # two identical copies, nothing lost


def test_cleanup_partial_removes_only_journal_owned_staging(tmp_path):
    ours, theirs = tr.fsutil.partial_path(tmp_path / "a"), tmp_path / "b.partial"
    ours.mkdir()
    (ours / tr.JOURNAL_NAME).write_text("", encoding="utf-8")
    theirs.mkdir()                                       # another tool's staging dir
    assert tr.cleanup_partial(tmp_path / "a") is True
    assert tr.cleanup_partial(tmp_path / "b") is False
    assert not ours.exists() and theirs.exists()


@pytest.mark.parametrize("case", ["same", "symlink_alias", "case_variant",
                                  "dst_inside_src", "src_inside_dst"])
def test_overlapping_source_and_destination_are_refused(tmp_path, case):
    src = tmp_path / "l" / "run1"
    _tree(src, {"a": b"1"})
    if case == "case_variant" and sys.platform not in ("darwin", "win32"):
        pytest.skip("case-insensitive file systems only")
    if case == "symlink_alias":
        (tmp_path / "alias").symlink_to(tmp_path / "l")
    dst = {"same": src,
           "symlink_alias": tmp_path / "alias" / "run1",
           "case_variant": tmp_path / "l" / "RUN1",
           "dst_inside_src": src / "inner",
           "src_inside_dst": tmp_path / "l"}[case]
    with pytest.raises(tr.Refused):
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert (src / "a").read_bytes() == b"1"


def test_already_present_verifies_the_destination_from_the_device(tmp_path, monkeypatch):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1", "b/c": b"2"})
    _tree(dst, {"a": b"1", "b/c": b"2"})
    evicted = []
    real = tr.hashing.evict
    monkeypatch.setattr(tr.hashing, "evict", lambda p: (evicted.append(tr.Path(p)), real(p))[1])
    r = tr.move_dataset(src, dst)
    assert r.state == "already_present"
    assert dst / "a" in evicted and dst / "b" / "c" in evicted


def test_a_file_added_to_the_source_during_the_copy_stops_the_move(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1" * 100, "b": b"2" * 100})
    committed = []

    def progress(done, total):
        (src / "late.bin").write_bytes(b"late")

    with pytest.raises(tr.SourceChanged):
        tr.move_dataset(src, dst, on_progress=progress, on_committed=committed.append,
                        free_bytes=1 << 30, appledouble=False)
    assert (src / "late.bin").exists() and committed == []
    with pytest.raises(tr.ConflictError):              # the rerun names the extra file
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert (src / "late.bin").exists()


def test_a_foreign_staging_folder_is_refused_and_left_alone(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})
    foreign = tr.fsutil.partial_path(dst)
    _tree(foreign, {"foreign.bin": b"theirs"})
    with pytest.raises(tr.Refused, match="not owned"):
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert (foreign / "foreign.bin").read_bytes() == b"theirs"
    assert not (foreign / tr.JOURNAL_NAME).exists()
    assert (src / "a").exists() and not dst.exists()


def test_a_resumed_partial_drops_files_no_longer_in_the_source(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1", "gone": b"2", "d/x": b"3"})
    with pytest.raises(tr.Cancelled):
        tr.move_dataset(src, dst, cancel=lambda: True, free_bytes=1 << 30, appledouble=False)
    partial = tr.fsutil.partial_path(dst)
    _tree(partial, {"gone": b"2", "old_dir/y": b"4"})  # left by an earlier attempt
    (src / "gone").unlink()
    r = tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert r.state == "moved"
    assert not (dst / "gone").exists() and not (dst / "old_dir").exists()
    assert hs.tree_hash(dst).hexdigest == r.content_hash


def test_moving_the_destinations_own_staging_folder_is_refused(tmp_path):
    dst = tmp_path / "d" / "run1"
    src = tr.fsutil.partial_path(dst)
    _tree(src, {"a": b"1", tr.JOURNAL_NAME: b""})
    with pytest.raises(tr.Refused, match="staging"):
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert (src / "a").exists() and not dst.exists()


def test_a_journal_left_in_the_destination_by_a_crash_is_not_content(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})
    _tree(dst, {"a": b"1", tr.JOURNAL_NAME: b'{"rel": "a", "sha256": "x"}\n'})
    r = tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert r.state == "already_present" and not src.exists()


@pytest.mark.parametrize("case", ["missing", "symlinked_dir", "a_file"])
def test_a_source_that_is_not_a_real_folder_is_refused(tmp_path, case):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    committed = []
    if case == "symlinked_dir":
        _tree(tmp_path / "elsewhere", {"a": b"1"})
        src.parent.mkdir(parents=True)
        src.symlink_to(tmp_path / "elsewhere")
    elif case == "a_file":
        src.parent.mkdir(parents=True)
        src.write_bytes(b"not a folder")
    with pytest.raises(tr.Refused, match="not a folder|missing"):
        tr.move_dataset(src, dst, on_committed=committed.append,
                        free_bytes=1 << 30, appledouble=False)
    assert committed == [] and not dst.exists()
    if case == "symlinked_dir":
        assert (tmp_path / "elsewhere" / "a").exists()


def test_the_source_is_out_of_reach_while_the_move_commits(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})

    def commit(res):
        (src / "late.bin").write_bytes(b"late")          # a tool writing into the run right now

    with pytest.raises(OSError):
        tr.move_dataset(src, dst, on_committed=commit, free_bytes=1 << 30, appledouble=False)
    assert (src / "a").exists()                            # put back: nothing was committed
    assert not tr.fsutil.deleting_path(src).exists()


def test_a_failed_source_removal_after_commit_is_reported_and_finishable(tmp_path, monkeypatch):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1", "b/c": b"2"})
    real = tr.fsutil.remove_tree

    def stuck(path, *a, **k):
        if tr.Path(path).name.startswith(tr.fsutil.STAGING_PREFIX + "deleting."):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(tr.fsutil, "remove_tree", stuck)
    with pytest.raises(tr.SourceNotRemoved) as e:
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    monkeypatch.undo()
    assert e.value.result.state == "moved" and e.value.remaining.exists()
    assert not src.exists()                                 # the retry cannot re-offer it
    tr.finish_source_removal(e.value.remaining, dst)
    assert not e.value.remaining.exists() and (dst / "b" / "c").read_bytes() == b"2"


def test_finish_source_removal_refuses_anything_not_in_the_destination(tmp_path):
    left = tr.fsutil.deleting_path(tmp_path / "l" / "run1")
    dst = tmp_path / "d" / "run1"
    _tree(left, {"a": b"1", "only_here": b"unique"})
    _tree(dst, {"a": b"1"})
    with pytest.raises(tr.Refused, match="only_here"):
        tr.finish_source_removal(left, dst)
    assert (left / "only_here").exists()


def test_an_unfinished_removal_blocks_a_new_move_of_the_same_source(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})
    _tree(tr.fsutil.deleting_path(src), {"a": b"old"})
    with pytest.raises(tr.Refused, match="finish_source_removal"):
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert not dst.exists() and (src / "a").exists()


def test_the_guard_runs_inside_the_lock(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})
    events = []

    @contextlib.contextmanager
    def lock(key):
        events.append("lock")
        yield
        events.append("unlock")

    def guard(key):
        events.append("guard")
        return None

    tr.move_dataset(src, dst, guard=guard, lock=lock, free_bytes=1 << 30, appledouble=False)
    assert events[:2] == ["lock", "guard"]


def test_names_that_differ_only_in_case_or_normalization_are_refused(tmp_path, monkeypatch):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a.txt": b"1"})
    real = tr.hashing.iter_files
    monkeypatch.setattr(tr.hashing, "iter_files",
                        lambda root: ["A.txt", "a.txt"] if tr.Path(root) == src else real(root))
    with pytest.raises(tr.Refused, match="differ only in case"):
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    monkeypatch.undo()
    assert (src / "a.txt").exists() and not dst.exists()


@pytest.mark.skipif(sys.platform in ("darwin", "win32"), reason="needs a case-sensitive fs")
def test_real_case_clash_on_a_case_sensitive_fs(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"A.txt": b"1", "a.txt": b"2"})
    with pytest.raises(tr.Refused, match="differ only in case"):
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)


def test_a_missing_source_with_an_existing_destination_is_refused(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(dst, {"a": b"1"})
    src.parent.mkdir(parents=True)
    with pytest.raises(tr.Refused, match="missing|not a folder"):
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert (dst / "a").read_bytes() == b"1"


def test_finish_source_removal_records_the_move_before_deleting(tmp_path):
    left = tr.fsutil.deleting_path(tmp_path / "l" / "run1")
    dst = tmp_path / "d" / "run1"
    _tree(left, {"a": b"1"})
    _tree(dst, {"a": b"1"})
    seen = []
    tr.finish_source_removal(left, dst, key="run1",
                             on_committed=lambda r: seen.append((r.state, r.key, left.exists())))
    assert seen == [("already_present", "run1", True)] and not left.exists()


def test_a_crash_before_the_commit_points_the_rerun_at_the_leftover(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(tr.fsutil.deleting_path(src), {"a": b"1"})   # renamed, then crash
    _tree(dst, {"a": b"1"})
    with pytest.raises(tr.Refused, match="lab-storage-deleting"):
        tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)


def test_a_failed_rename_back_is_reported_not_hidden(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})

    def commit(res):
        _tree(src, {"new.bin": b"the tool recreated its folder"})
        raise RuntimeError("catalog write failed")

    with pytest.raises(tr.SourceNotRemoved) as e:
        tr.move_dataset(src, dst, on_committed=commit, free_bytes=1 << 30, appledouble=False)
    assert e.value.committed is False and e.value.remaining.exists()
    assert isinstance(e.value.__cause__, RuntimeError) and (src / "new.bin").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="directory chmod does not block deletes on Windows")
def test_a_source_that_cannot_be_removed_is_refused_before_copying(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})
    src.parent.chmod(0o555)
    try:
        with pytest.raises(tr.Refused, match="cannot be removed"):
            tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
        assert not dst.exists() and not tr.fsutil.partial_path(dst).exists()
    finally:
        src.parent.chmod(0o755)


def test_staging_folders_are_hidden_from_tool_listings(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1", "b": b"2"})
    with pytest.raises(tr.Cancelled):
        tr.move_dataset(src, dst, cancel=lambda: True, free_bytes=1 << 30, appledouble=False)
    visible = [p.name for p in dst.parent.iterdir() if not p.name.startswith(".")]
    assert visible == []                                     # what Vention/FLIR list today
    assert tr.fsutil.partial_path(dst).is_dir()


def test_an_old_tools_partial_is_neither_touched_nor_adopted(tmp_path):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})
    _tree(dst.with_name("run1.partial"), {"theirs.bin": b"old vention move"})
    r = tr.move_dataset(src, dst, free_bytes=1 << 30, appledouble=False)
    assert r.state == "moved" and not (dst / "theirs.bin").exists()
    assert (dst.with_name("run1.partial") / "theirs.bin").exists()


def test_a_source_held_open_is_refused_with_a_clear_message(tmp_path, monkeypatch):
    src, dst = tmp_path / "l" / "run1", tmp_path / "d" / "run1"
    _tree(src, {"a": b"1"})
    committed = []
    real = tr.fsutil.replace

    def held(s, d):
        if tr.Path(s) == src:
            raise PermissionError(32, "being used by another process", str(s))
        return real(s, d)

    monkeypatch.setattr(tr.fsutil, "replace", held)
    with pytest.raises(tr.Refused, match="open"):
        tr.move_dataset(src, dst, on_committed=committed.append,
                        free_bytes=1 << 30, appledouble=False)
    assert (src / "a").exists() and committed == [] and (dst / "a").exists()
