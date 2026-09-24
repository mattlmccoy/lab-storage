import json
import subprocess
import sys
import threading

import pytest

from lab_storage import jobs as jb
from lab_storage.jobs import JobBusy, JobError, JobStore

T0, T1 = "2026-09-23T20:00:00+00:00", "2026-09-23T20:05:00+00:00"

WORKER = (
    "import sys, time\n"
    "from lab_storage.jobs import JobStore\n"
    "s = JobStore(sys.argv[1])\n"
    "s.start('restore', ['a', 'b'], now='T0')\n"
    "s.update(items_done=1, current='b', now='T0', persist=True)\n"
    "print('started', flush=True)\n"
    "time.sleep(60)\n"
)


@pytest.fixture
def live_worker(tmp_path):
    """A job owned by another process; killed (SIGKILL) at teardown or by the test."""
    path = tmp_path / "jobs.json"
    proc = subprocess.Popen([sys.executable, "-c", WORKER, str(path)],
                            stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "started"
    yield path, proc
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=10)


def _kill(proc):
    proc.kill()
    proc.wait(timeout=10)


def test_start_update_finish_round_trip(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    j = s.start("move", ["a", "b"], now=T0)
    assert j.state == "running" and j.mode == "move" and j.items_total == 2
    s.update(items_done=1, current="b", bytes_done=5, bytes_total=10, now=T1, persist=True)
    s.finish("done", now=T1)
    j2 = JobStore(tmp_path / "jobs.json").current()
    assert j2.state == "done" and j2.items_done == 1 and j2.mode == "move"


def test_a_second_store_observes_a_live_job_and_cannot_start_another(live_worker):
    path, _proc = live_worker
    gui = JobStore(path)
    assert gui.current().state == "running" and gui.current().mode == "restore"
    with pytest.raises(JobBusy):
        gui.start("move", ["c"], now=T1)
    with pytest.raises(JobError):
        gui.update(items_done=2, now=T1)
    with pytest.raises(JobError):
        gui.finish("done", now=T1)
    assert JobStore(path).current().state == "running"        # never flipped


def test_a_crashed_owner_reads_interrupted(live_worker):
    path, proc = live_worker
    _kill(proc)                                                # SIGKILL: no cleanup ran
    j = JobStore(path).current()
    assert j.state == "interrupted" and j.mode == "restore" and j.items_done == 1


def test_an_interrupted_job_resumes_with_its_id_and_progress(live_worker):
    path, proc = live_worker
    before = JobStore(path).current()
    _kill(proc)
    s = JobStore(path)
    j = s.resume(now=T1)
    assert j.state == "running" and j.job_id == before.job_id and j.mode == "restore"
    assert j.items == ["a", "b"] and j.items_done == 1
    s.finish("done", now=T1)


def test_resume_needs_an_interrupted_job(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    with pytest.raises(JobError):
        s.resume(now=T0)
    s.start("move", ["a"], now=T0)
    s.finish("done", now=T1)
    with pytest.raises(JobError):
        s.resume(now=T1)


def test_an_observer_can_request_cancel_and_the_owner_sees_it(tmp_path):
    p = tmp_path / "jobs.json"
    worker = JobStore(p)
    worker.start("move", ["a", "b"], now=T0)
    gui = JobStore(p)                                          # same process, second instance
    assert worker.cancel_requested() is False
    gui.request_cancel(now=T1)
    assert worker.cancel_requested() is True and gui.cancel_requested() is True
    done = worker.finish("cancelled", now=T1)
    assert done.cancel_requested is True
    assert worker.cancel_requested() is False and gui.cancel_requested() is False


def test_one_job_at_a_time(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    s.start("move", ["a"], now=T0)
    with pytest.raises(JobBusy):
        s.start("move", ["b"], now=T0)


def test_a_failed_save_starts_nothing_and_releases_the_lock(tmp_path, monkeypatch):
    p = tmp_path / "jobs.json"
    s = JobStore(p)

    def boom(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(jb, "atomic_write_json", boom)
    with pytest.raises(OSError):
        s.start("move", ["a"], now=T0)
    monkeypatch.undo()
    assert s.current() is None
    JobStore(p).start("move", ["a"], now=T0)                   # the lock was released


def test_mode_is_an_open_string_and_always_echoed(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    j = s.start("copy", ["a"], now=T0)
    assert j.as_dict()["mode"] == "copy"


def test_errors_accumulate(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    s.start("move", ["a"], now=T0)
    s.add_error("a: conflict", now=T1)
    s.finish("failed", now=T1)
    assert JobStore(tmp_path / "jobs.json").current().errors == ["a: conflict"]


def test_current_returns_a_copy(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    s.start("move", ["a"], now=T0)
    snap = s.current()
    snap.items_done = 99
    snap.errors.append("tampered")
    assert s.current().items_done == 0 and s.current().errors == []


def test_update_refuses_protected_and_unknown_fields(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    s.start("move", ["a"], now=T0)
    for bad in ({"state": "done"}, {"mode": "copy"}, {"errors": []}, {"bogus": 1}):
        with pytest.raises(JobError):
            s.update(now=T1, **bad)
    assert s.current().state == "running" and s.current().mode == "move"


def test_operations_without_a_running_job_are_refused(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    for call in (lambda: s.update(items_done=1, now=T1),
                 lambda: s.add_error("x", now=T1),
                 lambda: s.request_cancel(now=T1),
                 lambda: s.finish("done", now=T1)):
        with pytest.raises(JobError):
            call()
    s.start("move", ["a"], now=T0)
    s.finish("done", now=T1)
    with pytest.raises(JobError):
        s.finish("failed", now=T1)                       # a finished job stays finished


@pytest.mark.parametrize("body", [
    "{not json",
    json.dumps({"job_id": "x"}),
    json.dumps([1]),
    json.dumps({"job_id": "x", "state": "done", "mode": "move", "items": [], "items_total": 0,
                "surprise": 1}),
    json.dumps({"job_id": "x", "state": "exploded", "mode": "move", "items": [],
                "items_total": 0}),
    json.dumps({"job_id": "x", "state": "done", "mode": "move", "items": "a,b",
                "items_total": 2}),
])
def test_an_unreadable_job_file_raises_job_error_and_is_kept(tmp_path, body):
    p = tmp_path / "jobs.json"
    p.write_text(body, encoding="utf-8")
    with pytest.raises(JobError):
        JobStore(p)
    assert p.read_text(encoding="utf-8") == body


def test_readers_never_see_a_half_applied_update(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    s.start("move", ["a"], now=T0)
    stop, bad = threading.Event(), []

    def reader():
        while not stop.is_set():
            j = s.current()
            if j.bytes_done != j.bytes_total:
                bad.append((j.bytes_done, j.bytes_total))

    t = threading.Thread(target=reader)
    t.start()
    for i in range(2000):
        s.update(bytes_done=i, bytes_total=i, now=T1)
    stop.set()
    t.join()
    assert bad == []


def test_a_late_cancel_aimed_at_a_finished_job_never_cancels_the_next(tmp_path):
    p = tmp_path / "jobs.json"
    a = JobStore(p)
    a_id = a.start("move", ["x"], now=T0).job_id
    observer = JobStore(p)
    a.finish("done", now=T1)
    b = JobStore(p)
    b.start("move", ["y"], now=T1)
    p.with_name(p.name + ".cancel").write_text(a_id, encoding="utf-8")   # the late click
    assert b.cancel_requested() is False
    observer.request_cancel(now=T1)                                       # a fresh click
    assert b.cancel_requested() is True


def test_a_cancel_requested_before_a_crash_survives_it(live_worker):
    path, proc = live_worker
    JobStore(path).request_cancel(now=T1)
    _kill(proc)
    j = JobStore(path).current()
    assert j.state == "interrupted" and j.cancel_requested is True


def test_a_filesystem_without_locks_raises_job_error(tmp_path, monkeypatch):
    from lab_storage.identity import MarkerError

    def no_flock(fd):
        raise MarkerError("cannot lock the marker ([Errno 45] Operation not supported)")

    monkeypatch.setattr(jb, "_try_lock", no_flock)
    with pytest.raises(JobError, match="local disk"):
        JobStore(tmp_path / "jobs.json").start("move", ["a"], now=T0)


def test_a_jobs_file_reached_through_a_symlink_shares_the_lock(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    owner = JobStore(tmp_path / "a" / "jobs.json")
    owner.start("move", ["x"], now=T0)
    (tmp_path / "b" / "jobs.json").symlink_to(tmp_path / "a" / "jobs.json")
    other = JobStore(tmp_path / "b" / "jobs.json")
    assert other.current().state == "running"
    with pytest.raises(JobBusy):
        other.start("move", ["y"], now=T1)


def test_a_first_job_creates_the_jobs_folder(tmp_path):
    s = JobStore(tmp_path / "state" / "jobs.json")
    s.start("move", ["a"], now=T0)
    assert s.current().state == "running"


def test_an_observer_sees_a_crashed_owner_as_interrupted_without_reopening(live_worker):
    path, proc = live_worker
    observer = JobStore(path)
    assert observer.current().state == "running"
    _kill(proc)
    assert observer.current().state == "interrupted"


def test_start_never_silently_replaces_an_interrupted_job(live_worker):
    path, proc = live_worker
    _kill(proc)
    s = JobStore(path)
    with pytest.raises(JobError, match="resume"):
        s.start("move", ["c"], now=T1)
    assert s.current().state == "interrupted" and s.current().items == ["a", "b"]
    j = s.start("move", ["c"], now=T1, discard_interrupted=True)
    assert j.items == ["c"]


def test_a_stale_snapshot_never_marks_a_finished_job_interrupted(tmp_path):
    p = tmp_path / "jobs.json"
    owner = JobStore(p)
    owner.start("move", ["a"], now=T0)
    observer = JobStore(p)
    stale = jb._load(observer.path)                 # read while the job was still running
    owner.update(items_done=1, now=T1, persist=True)
    owner.finish("done", now=T1)
    j = observer._reclassify_if_orphaned(stale)
    assert j.state == "done" and j.items_done == 1
    assert JobStore(p).current().state == "done"
