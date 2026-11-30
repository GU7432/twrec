"""Recording sessions, run against a fake streamlink process."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import twrec.ia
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


# ───────────── twrec dies while recording ─────────────

# Starts a recording, prints streamlink's pid and waits to be killed
RECORDER = """
import sys, time
from pathlib import Path
import twrec.recorder
from twrec.config import Config

twrec.recorder.streamlink_bin = lambda: sys.argv[2]
seg = twrec.recorder.Segment(Config(Path(sys.argv[1])), "foo", {stream!r}, None, 0)
print(seg.proc.pid, flush=True)
time.sleep(60)
"""


def test_recording_is_left_alone_while_its_streamlink_outlives_twrec(make_cfg, tmp_path):
    cfg = make_cfg()
    script = tmp_path / "streamlink"
    script.write_text(FAKE_STREAMLINK)
    script.chmod(0o755)
    twrec_proc = subprocess.Popen([sys.executable, "-c", RECORDER.format(stream=STREAM), str(cfg.path), str(script)],
                                  stdout=subprocess.PIPE, text=True)
    streamlink = None
    try:
        streamlink = int(twrec_proc.stdout.readline())
        ((path, job),) = twrec.jobs.list_jobs(cfg)
        media = path.parent / job["file"]
        wait_for_data(media)
        twrec_proc.kill()
        twrec_proc.wait()

        before = path.read_bytes()
        assert not twrec.jobs.remux_only(cfg, path)
        assert not twrec.ia.process_job(cfg, path, lambda *a: None, retry=True)
        (entry,) = twrec.jobs.local_files(cfg)
        assert "busy" in twrec.jobs.delete_entry(entry)
        assert media.exists() and path.read_bytes() == before
    finally:
        twrec_proc.kill()
        twrec_proc.wait()
        twrec_proc.stdout.close()
        if streamlink:
            os.kill(streamlink, signal.SIGKILL)

    deadline = time.monotonic() + 10
    while not twrec.jobs.remux_only(cfg, path):  # once streamlink is gone, the recording is picked up
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert load(path)["status"] == "ready"
    assert media_names(path.parent) == ["foo-2026-01-02.ts"]
