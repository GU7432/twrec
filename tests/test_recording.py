"""Recording sessions, run against a fake streamlink process."""

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import twrec.jobs
import twrec.recorder
import twrec.util
from conftest import MEDIA, load, media_names

STREAM = {"id": "42", "title": "Hello", "game": "", "created_at": "2026-01-02T12:00:00Z", "display_name": "Foo"}

# Records some data, then keeps running until it gets SIGINT
FAKE_STREAMLINK = f"""#!{sys.executable}
import signal, sys, time
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
with open(sys.argv[sys.argv.index("--output") + 1], "wb") as f:
    f.write(b"v" * {len(MEDIA)})
time.sleep(60)
"""


def wait_for_data(path):
    deadline = time.monotonic() + 10
    while twrec.util.fsize(path) < len(MEDIA):
        assert time.monotonic() < deadline, "fake streamlink wrote nothing"
        time.sleep(0.01)


@pytest.fixture
def segments(monkeypatch, tmp_path):
    """Use the fake streamlink, and collect every Segment so that none outlives the test."""
    script = tmp_path / "streamlink"
    script.write_text(FAKE_STREAMLINK)
    script.chmod(0o755)
    monkeypatch.setattr(twrec.recorder, "streamlink_bin", lambda: str(script))
    started = []

    class Segment(twrec.recorder.Segment):
        def __init__(self, *args):
            super().__init__(*args)
            started.append(self)
            wait_for_data(self.file)

    monkeypatch.setattr(twrec.recorder, "Segment", Segment)
    yield started
    for seg in started:
        if seg.running():
            seg.proc.kill()
        seg.proc.wait()


@pytest.fixture
def make_session():
    def make(cfg):
        done = []
        watcher = SimpleNamespace(cfg=cfg, _rec_done=done.append, twitch=SimpleNamespace(
            auth_token=None, check=lambda logins: {login: STREAM for login in logins}))
        return twrec.recorder.Session(watcher, "foo", STREAM), done

    return make


def assert_stopped_and_saved(cfg, session, done, seg):
    assert not seg.running()
    assert done == [session] and session.ok and session.active == []
    job = load(seg.job_path)
    assert job["status"] == "ready"
    assert media_names(cfg.output_dir / "foo") == [job["file"]]
    lock = twrec.util.try_lock(twrec.jobs.lock_path(seg.job_path))
    assert lock is not None  # released, so the job can be uploaded
    twrec.util.unlock(lock)


def test_error_right_after_start_stops_streamlink_and_keeps_the_recording(
        make_cfg, make_session, segments, monkeypatch):
    cfg = make_cfg()
    session, done = make_session(cfg)
    real, calls = twrec.jobs.job_identifier, []

    def fail_once(cfg, job):
        calls.append(job)
        if len(calls) == 1:
            raise KeyError("typo")
        return real(cfg, job)

    monkeypatch.setattr(twrec.recorder, "job_identifier", fail_once)
    session.run()
    assert len(segments) == 1
    assert_stopped_and_saved(cfg, session, done, segments[0])


def test_error_starting_the_next_segment_stops_and_saves_the_current_one(
        make_cfg, make_session, segments, monkeypatch):
    cfg = make_cfg('remux_mp4 = false\nsegment = "1s"')
    session, done = make_session(cfg)
    real = twrec.recorder.Segment

    def only_once(*args):
        if segments:
            raise OSError("no space left")
        return real(*args)

    monkeypatch.setattr(twrec.recorder, "Segment", only_once)
    session.run()
    assert len(segments) == 1
    assert_stopped_and_saved(cfg, session, done, segments[0])


def test_stopping_a_session_saves_the_recording(make_cfg, make_session, segments):
    cfg = make_cfg()
    session, done = make_session(cfg)
    session.start()
    deadline = time.monotonic() + 10
    while not session.active and time.monotonic() < deadline:
        time.sleep(0.01)
    session.stop()
    session.join(timeout=10)
    assert not session.is_alive()
    assert_stopped_and_saved(cfg, session, done, segments[0])


def test_streamlink_that_cannot_start_leaves_nothing_behind(make_cfg, make_session, monkeypatch, tmp_path):
    cfg = make_cfg()
    monkeypatch.setattr(twrec.recorder, "streamlink_bin", lambda: str(tmp_path / "missing"))
    fds = len(os.listdir("/proc/self/fd"))
    for _ in range(3):  # the watcher keeps retrying while the channel is live
        session, done = make_session(cfg)
        session.run()
        assert done == [session] and not session.ok and session.active == []
    assert [p.name for p in (cfg.output_dir / "foo").iterdir()] == ["streamlink.log"]
    assert twrec.jobs.list_jobs(cfg) == []
    assert len(os.listdir("/proc/self/fd")) == fds


def test_job_that_cannot_be_written_leaves_nothing_behind(make_cfg, make_session, monkeypatch):
    cfg = make_cfg()
    real = Path.replace

    def replace(self, target):
        if self.name.endswith(".job.json.tmp"):
            raise OSError("no space left")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    fds = len(os.listdir("/proc/self/fd"))
    session, done = make_session(cfg)
    session.run()
    assert done == [session] and not session.ok
    assert list((cfg.output_dir / "foo").iterdir()) == []
    assert len(os.listdir("/proc/self/fd")) == fds
