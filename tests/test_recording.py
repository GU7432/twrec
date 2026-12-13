"""Recording sessions, run against a fake streamlink process."""

import errno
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
import twrec.upload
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


def test_stopping_before_session_starts_spawns_no_segment(make_cfg, make_session, segments):
    cfg = make_cfg()
    session, done = make_session(cfg)
    session.stop()
    session.run()
    assert segments == [] and done == [session] and not session.ok


def test_stopping_during_segment_rollover_does_not_start_new_segment(make_cfg, make_session, segments):
    cfg = make_cfg('remux_mp4 = false\nsegment = "1s"')
    session, done = make_session(cfg)

    def check_during_stop(logins):
        session.stop()  # shutdown arrives while the live check before the next segment is in flight
        return {login: STREAM for login in logins}

    session.w.twitch.check = check_during_stop
    session.run()
    assert len(segments) == 1
    assert_stopped_and_saved(cfg, session, done, segments[0])


def test_segment_stop_sends_sigint_only_once_concurrently(make_cfg, segments):
    import threading
    cfg = make_cfg()
    seg = twrec.recorder.Segment(cfg, "foo", STREAM, None, 0)
    sent = []
    real_poll, real_send = seg.proc.poll, seg.proc.send_signal

    def slow_poll():
        time.sleep(0.02)
        return real_poll()

    def track_send(sig):
        sent.append(sig)
        real_send(sig)

    seg.proc.poll = slow_poll
    seg.proc.send_signal = track_send
    barrier = threading.Barrier(4)
    threads = [threading.Thread(target=lambda: (barrier.wait(), seg.stop())) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    seg.finish()
    assert sent == [signal.SIGINT]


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
        assert not twrec.upload.process_job(cfg, path, lambda *a: None, retry=True)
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


@pytest.mark.parametrize("nohup", [False, True])
def test_closing_the_terminal_stops_cleanly_unless_started_with_nohup(make_cfg, monkeypatch, nohup):
    cfg = make_cfg()
    watcher = twrec.recorder.Watcher(cfg, upload=False)
    sigs = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    old = {s: signal.getsignal(s) for s in sigs}
    stopped = []

    def tick():
        os.kill(os.getpid(), signal.SIGHUP)
        time.sleep(0.01)
        stopped.append(watcher.stop_ev.is_set())
        watcher.stop_ev.set()
        watcher.wake_ev.set()

    monkeypatch.setattr(watcher, "_tick", tick)
    try:
        signal.signal(signal.SIGHUP, signal.SIG_IGN if nohup else signal.SIG_DFL)
        watcher.run()
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)
    assert stopped == [not nohup]


# ───────────── errors in the watcher ─────────────


def run_ticks(watcher, monkeypatch, n):
    """Run the watcher for n rounds of its main loop, without waiting or installing signal handlers."""
    rounds = []

    def wait(timeout):
        rounds.append(timeout)
        if len(rounds) == n:
            watcher.stop_ev.set()

    monkeypatch.setattr(signal, "signal", lambda *a: None)
    monkeypatch.setattr(watcher.wake_ev, "wait", wait)
    watcher.run()
    assert len(rounds) == n


def test_watcher_survives_a_full_disk(make_cfg, monkeypatch, caplog):
    cfg = make_cfg()
    watcher = twrec.recorder.Watcher(cfg, upload=False)
    real, calls = twrec.recorder.write_json, []

    def write_json(path, data, **kwargs):
        calls.append(path)
        if len(calls) <= 3:
            raise OSError(errno.ENOSPC, "No space left on device")
        real(path, data, **kwargs)

    monkeypatch.setattr(twrec.recorder, "write_json", write_json)
    run_ticks(watcher, monkeypatch, 5)
    assert calls == [cfg.state_file] * 5
    assert caplog.text.count("Failed to write state.json") == 1  # not on every attempt
    assert not watcher.state_error


def test_watcher_survives_an_unreadable_channel_list(make_cfg, monkeypatch):
    cfg = make_cfg()
    cfg.channels_file.write_text("foo\n")
    watcher = twrec.recorder.Watcher(cfg, upload=False)
    checks = []
    monkeypatch.setattr(watcher.twitch, "check", lambda logins: checks.append(logins) or {})
    real, calls = cfg.channels, []

    def channels():
        calls.append(1)
        if 1 < len(calls) < 5:  # the first call is the log message at startup
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return real()

    monkeypatch.setattr(cfg, "channels", channels)
    monkeypatch.setattr(cfg, "check_interval", 0)
    run_ticks(watcher, monkeypatch, 4)
    assert checks and checks[-1] == ["foo"]


def test_worker_survives_an_unreadable_channel_list(make_cfg, make_job, monkeypatch):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    cfg.channels_file.write_bytes(b"\xff\xfe")
    watcher = twrec.recorder.Watcher(cfg, upload=False)

    def remux(src, lock):
        raise ValueError("boom")

    monkeypatch.setattr(twrec.jobs, "remux", remux)
    waits = []

    def wait(timeout):
        waits.append(load(path)["status"])
        cfg.channels_file.write_text("foo\n")
        if len(waits) == 2:
            watcher.stop_ev.set()

    monkeypatch.setattr(watcher.stop_ev, "wait", wait)
    watcher.worker()
    assert waits == ["recording", "attention"]  # untouched at first, then processed


def test_channel_that_cannot_be_started_does_not_block_others(make_cfg, monkeypatch):
    cfg = make_cfg()
    cfg.channels_file.write_text("bad\ngood\n")
    watcher = twrec.recorder.Watcher(cfg, upload=False)
    monkeypatch.setattr(watcher.twitch, "check", lambda logins: {login: STREAM for login in logins})
    broken = {"bad"}

    class Session:
        def __init__(self, watcher, login, stream):
            self.login = login

        def start(self):
            if self.login in broken:
                raise RuntimeError("can't start new thread")

    monkeypatch.setattr(twrec.recorder, "Session", Session)
    watcher.check()
    assert list(watcher.recs) == ["good"]
    broken.clear()
    watcher.check()  # tried again
    assert set(watcher.recs) == {"good", "bad"}


def test_file_notes_when_its_first_data_arrived_and_what_changed(make_cfg, make_session, segments):
    cfg = make_cfg()
    session, done = make_session(cfg)
    seg = session._new_segment(STREAM)
    deadline = time.monotonic() + 5
    while seg.media_start is None:
        assert time.monotonic() < deadline, "media_start was not noted"
        time.sleep(0.02)
    assert seg.started <= seg.media_start <= time.time()
    assert load(seg.job_path)["media_start"] == seg.media_start
    session.w.live = {"foo": {**STREAM, "title": "Chess now", "game": "Chess"}}
    session._note_changes()
    session._note_changes()  # nothing new
    seg.stop()
    assert session._finish(seg)
    [h] = twrec.util.read_jsonl(cfg.history_file)
    assert h["media_start"] == seg.media_start
    assert h["stream_started_at"] == STREAM["created_at"]
    assert h["part"] == 1
    assert [(c["title"], c["game"]) for c in h["changes"]] == [("Chess now", "Chess")]
    assert load(seg.job_path)["changes"] == h["changes"]
