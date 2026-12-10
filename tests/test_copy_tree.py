import errno
import json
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


def test_copy_tree_copies_verifies_and_skips_junk(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a.bin": os.urandom(3_000_000), "d/.zattrs": b"{}", "._a.bin": b"ad"})
    r = tr.copy_tree(src, dst)
    assert r.verified and r.files_copied == 2 and r.files_skipped == 0 and not r.errors
    assert hs.tree_hash(src).hexdigest == hs.tree_hash(dst).hexdigest
    assert not (dst / "._a.bin").exists()
    assert not list(dst.rglob("*.part"))


def test_copy_tree_skips_identical_files_on_rerun(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": b"1" * 1000, "b": b"2" * 1000})
    tr.copy_tree(src, dst)
    r = tr.copy_tree(src, dst)
    assert r.files_copied == 0 and r.files_skipped == 2 and r.verified


def test_copy_tree_resumes_from_its_journal_after_cancel(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {f"f{i}": bytes([i]) * 1000 for i in range(5)})
    journal = dst / tr.JOURNAL_NAME
    seen = {"n": 0}

    def cancel():
        seen["n"] += 1
        return seen["n"] > 3                      # cancel after 3 files

    with pytest.raises(tr.Cancelled):
        tr.copy_tree(src, dst, cancel=cancel, journal=journal)
    r = tr.copy_tree(src, dst, journal=journal)
    assert r.verified and r.files_skipped == 3 and r.files_copied == 2


def test_copy_tree_reports_a_verify_mismatch(tmp_path, monkeypatch):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": b"hello"})
    real = hs.hash_file

    def corrupt(path, *, nocache=False):
        d, b = real(path, nocache=nocache)
        return ("0" * 64, b) if nocache else (d, b)

    monkeypatch.setattr(tr.hashing, "hash_file", corrupt)
    r = tr.copy_tree(src, dst)
    assert not r.verified and "a" in r.errors[0]


def test_copy_tree_copies_empty_directories(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": b"1"})
    (src / "empty").mkdir()
    (src / "d" / "sub").mkdir(parents=True)
    (src / ".Spotlight-V100").mkdir()                  # junk directory: not copied
    tr.copy_tree(src, dst)
    assert (dst / "empty").is_dir() and (dst / "d" / "sub").is_dir()
    assert not (dst / ".Spotlight-V100").exists()


def test_copy_tree_flushes_every_directory_and_ends_on_the_parent(tmp_path, monkeypatch):
    src, dst = tmp_path / "src", tmp_path / "area" / "dst"
    _tree(src, {"x/y/z.bin": b"1", "top.bin": b"2"})
    seen = []
    monkeypatch.setattr(tr.fsutil, "flush_paths", lambda paths: (seen.extend(paths), True)[1])
    r = tr.copy_tree(src, dst)
    for d in (dst / "x" / "y", dst / "x", dst, dst.parent):
        assert d in seen                               # every directory entry is synced
    assert seen[-1] == dst.parent                      # the device flush runs through the parent
    assert r.device_flushed is True


@pytest.mark.skipif(sys.platform != "darwin", reason="F_NOCACHE is macOS-only")
def test_destination_is_written_without_caching(tmp_path, monkeypatch):
    """Review C1 (measured): F_NOCACHE on the verify READ does not evict pages the copy WROTE,
    so the verify compared RAM with RAM. The write descriptor must be no-cache before any byte."""
    import fcntl
    src = tmp_path / "s"
    src.write_bytes(b"x" * 1000)
    events = []
    real_fcntl, real_write = fcntl.fcntl, os.write

    def spy_fcntl(fd, cmd, *a):
        events.append(("fcntl", fd, cmd, a))
        return real_fcntl(fd, cmd, *a)

    def spy_write(fd, data):
        events.append(("write", fd))
        return real_write(fd, data)

    monkeypatch.setattr(fcntl, "fcntl", spy_fcntl)
    monkeypatch.setattr(tr.os, "write", spy_write)
    tr._copy_stream(src, tmp_path / "d")
    first_write = next(i for i, e in enumerate(events) if e[0] == "write")
    fd = events[first_write][1]
    assert ("fcntl", fd, tr.hashing.F_NOCACHE, (1,)) in events[:first_write]
    assert (tmp_path / "d").read_bytes() == b"x" * 1000


@pytest.mark.skipif(sys.platform == "win32", reason="Windows filenames cannot contain a newline")
def test_journal_is_json_lines_and_survives_a_torn_last_line(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": b"1", "we\nird": b"2"})
    journal = tmp_path / "j"
    tr.copy_tree(src, dst, journal=journal)
    lines = journal.read_text(encoding="utf-8").splitlines()
    assert sorted(json.loads(x)["rel"] for x in lines) == ["a", "we\nird"]
    with open(journal, "a", encoding="utf-8") as f:
        f.write('{"rel": "tor')                       # crash mid-append
    r = tr.copy_tree(src, dst, journal=journal)
    assert r.verified and r.files_skipped == 2


def test_missing_destination_directory_fails_the_verify(tmp_path, monkeypatch):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": b"1"})
    (src / "empty").mkdir()

    def flush_then_lose_the_dir(paths):              # the directory vanishes before verify
        (dst / "empty").rmdir()
        return True

    monkeypatch.setattr(tr.fsutil, "flush_paths", flush_then_lose_the_dir)
    r = tr.copy_tree(src, dst)
    assert not r.verified and any("empty" in e for e in r.errors)


def test_copy_result_carries_every_files_verified_digest(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": b"1"})
    tr.copy_tree(src, dst)                            # "a" is now already on the destination
    _tree(src, {"café": b"22"})
    r = tr.copy_tree(src, dst)                        # one skipped, one written
    assert (r.files_skipped, r.files_copied) == (1, 1)
    assert hs.TreeHash.from_files(r.digests).hexdigest == hs.tree_hash(src).hexdigest


def test_progress_reports_bytes(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": b"x" * 10, "b": b"y" * 20})
    ticks = []
    tr.copy_tree(src, dst, on_progress=lambda done, total: ticks.append((done, total)))
    assert ticks[-1] == (30, 30)


def test_skipped_files_are_flushed_evicted_and_reverified(tmp_path, monkeypatch):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": b"1" * 100, "b": b"2" * 100})
    tr.copy_tree(src, dst)
    flushed, events = [], []
    real_flush, real_evict, real_hash = tr.fsutil.flush_paths, tr.hashing.evict, tr.hashing.hash_file
    monkeypatch.setattr(tr.fsutil, "flush_paths", lambda ps: (flushed.extend(ps), real_flush(ps))[1])
    monkeypatch.setattr(tr.hashing, "evict",
                        lambda p: (events.append(("evict", tr.Path(p))), real_evict(p))[1])

    def spy_hash(p, *, nocache=False):
        if nocache:
            events.append(("verify", tr.Path(p)))
        return real_hash(p, nocache=nocache)

    monkeypatch.setattr(tr.hashing, "hash_file", spy_hash)
    r = tr.copy_tree(src, dst)
    assert r.files_skipped == 2 and r.verified
    for name in ("a", "b"):
        assert dst / name in flushed                               # skipped files are flushed
        last_verify = max(i for i, e in enumerate(events) if e == ("verify", dst / name))
        assert events[last_verify - 1] == ("evict", dst / name)   # evicted right before it


def test_a_journaled_file_corrupted_later_fails_the_verify(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": b"1" * 100, "b": b"2" * 100})
    journal = tmp_path / "j"
    tr.copy_tree(src, dst, journal=journal)
    (dst / "a").write_bytes(b"X" * 100)              # same size, different bytes (unclean unplug)
    r = tr.copy_tree(src, dst, journal=journal)
    assert not r.verified and any(e.startswith("a:") for e in r.errors)


def test_a_failure_mid_file_leaves_no_part_and_an_owned_journal(tmp_path, monkeypatch):
    src, part_dir = tmp_path / "src", tmp_path / "run1.partial"
    _tree(src, {"a": b"1" * 100, "b": b"2" * 100})
    calls = {"n": 0}
    real_copy, real_write = tr._copy_stream, os.write

    def copy(s, d):
        calls["n"] += 1
        return real_copy(s, d)

    def write(fd, data):
        if calls["n"] >= 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(tr, "_copy_stream", copy)
    monkeypatch.setattr(tr.os, "write", write)
    with pytest.raises(OSError):
        tr.copy_tree(src, part_dir, journal=part_dir / tr.JOURNAL_NAME)
    monkeypatch.undo()
    assert not list(part_dir.rglob("*" + tr.fsutil.PART_SUFFIX))
    assert (part_dir / tr.JOURNAL_NAME).exists()    # owned: cleanup_partial may remove it
    assert (src / "a").exists() and (src / "b").exists()


def test_copy_tree_never_overwrites_a_differing_file_by_default(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": b"new", "b": b"2"})
    _tree(dst, {"a": b"edited on the drive"})
    with pytest.raises(tr.ConflictError) as e:
        tr.copy_tree(src, dst)
    assert e.value.diff.differ == ["a"]
    assert (dst / "a").read_bytes() == b"edited on the drive" and (dst / "b").read_bytes() == b"2"


def test_copy_tree_overwrites_only_when_asked(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": b"new"})
    _tree(dst, {"a": b"old-and-longer"})
    r = tr.copy_tree(src, dst, overwrite=True)
    assert r.verified and (dst / "a").read_bytes() == b"new"
