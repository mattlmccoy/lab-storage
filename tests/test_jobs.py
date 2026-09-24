import json
import threading

import pytest

from lab_storage.jobs import JobBusy, JobError, JobStore

T0, T1 = "2026-09-23T20:00:00+00:00", "2026-09-23T20:05:00+00:00"


def test_start_update_finish_round_trip(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    j = s.start("move", ["a", "b"], now=T0)
    assert j.state == "running" and j.mode == "move" and j.items_total == 2
    s.update(items_done=1, current="b", bytes_done=5, bytes_total=10, now=T1, persist=True)
    s.finish("done", now=T1)
    j2 = JobStore(tmp_path / "jobs.json").current()
    assert j2.state == "done" and j2.items_done == 1 and j2.mode == "move"


def test_a_running_job_reads_interrupted_after_restart(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    s.start("restore", ["a"], now=T0)
    reloaded = JobStore(tmp_path / "jobs.json").current()
    assert reloaded.state == "interrupted" and reloaded.mode == "restore"


def test_one_job_at_a_time(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    s.start("move", ["a"], now=T0)
    with pytest.raises(JobBusy):
        s.start("move", ["b"], now=T0)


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


def test_cancel_is_requested_through_the_store(tmp_path):
    s = JobStore(tmp_path / "jobs.json")
    s.start("move", ["a", "b"], now=T0)
    assert s.cancel_requested() is False
    s.request_cancel(now=T1)
    assert s.cancel_requested() is True
    s.finish("cancelled", now=T1)
    assert s.cancel_requested() is False                 # only a running job can be cancelled


@pytest.mark.parametrize("body", ["{not json", json.dumps({"job_id": "x"}), json.dumps([1]),
                                  json.dumps({"job_id": "x", "state": "done", "mode": "move",
                                              "items": [], "items_total": 0, "surprise": 1})])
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
