"""Stopping `twrec run`: bounded in time, nothing left running, what was recorded is kept, and what was
given up does not count as a failure. Runs a real `twrec run` against a fake Twitch and streamlink."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

import twrec.cli
import twrec.config
import twrec.ia
import twrec.jobs
import twrec.stopping
import twrec.upload
import twrec.util
import twrec.youtube
from conftest import load

# MODE=good: exits on the first SIGINT. slow: like the real streamlink, closes its file on the first
# SIGINT, then cleans up for a long time, unless a second SIGINT comes. deaf: ignores SIGINT.
FAKE_STREAMLINK = f"""#!{sys.executable}
import os, signal, sys, time
mode = os.environ["MODE"]
f = open(sys.argv[sys.argv.index("--output") + 1], "wb")
hits = []
def on_int(*a):
    hits.append(1)
    if mode == "good" or len(hits) > 1:
        sys.exit(130)
    f.close()
    time.sleep(120)
signal.signal(signal.SIGINT, signal.SIG_IGN if mode == "deaf" else on_int)
while True:
    if not f.closed:
        f.write(b"v" * 100_000)
        f.flush()
    time.sleep(0.2)
"""

# Always live; streamlink is the fake one
LAUNCHER = """
import logging, sys
from pathlib import Path
logging.basicConfig(level=logging.INFO, format="%(message)s")
import twrec.config, twrec.recorder as r
r.streamlink_bin = lambda: sys.argv[2]
r.Twitch.check = lambda self, logins: {l: {"id": "1", "title": "t", "game": "", "created_at": "",
                                           "display_name": l} for l in logins}
r.Watcher(twrec.config.Config(Path(sys.argv[1])), upload=False).run()
"""


@pytest.fixture
def watcher(tmp_path):
    """Start `twrec run` recording two channels with the fake streamlink in the given mode."""
    procs = []
    script = tmp_path / "bin" / "streamlink"  # named like the real one, so that leftovers are recognized

    def start(mode, stop_timeout=2):
        script.parent.mkdir(exist_ok=True)
        script.write_text(FAKE_STREAMLINK)
        script.chmod(0o755)
        (tmp_path / "config.toml").write_text(f"remux_mp4 = false\nstop_timeout = {stop_timeout}\n")
        (tmp_path / "channels.txt").write_text("aaa\nbbb\n")
        cfg = twrec.config.Config(tmp_path / "config.toml")
        p = subprocess.Popen([sys.executable, "-c", LAUNCHER, str(cfg.path), str(script)],
                             env={**os.environ, "MODE": mode}, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        procs.append(p)
        deadline = time.monotonic() + 15
        while len(list(cfg.output_dir.glob("*/rec_*.ts"))) < 2 or not all(
                f.stat().st_size for f in cfg.output_dir.glob("*/rec_*.ts")):
            assert time.monotonic() < deadline and p.poll() is None, p.stdout.read() if p.poll() is not None else ""
            time.sleep(0.1)
        return SimpleNamespace(proc=p, cfg=cfg, pid=twrec.jobs.watcher_pid(cfg))

    yield start
    for p in procs:
        if p.poll() is None:
            p.kill()
        p.wait()
    for pid in streamlinks(tmp_path):
        os.kill(pid, signal.SIGKILL)


def streamlinks(tmp_path) -> list[int]:
    return [int(d.name) for d in Path("/proc").glob("[0-9]*")
            if str(tmp_path / "bin" / "streamlink") in twrec.stopping.cmdline(int(d.name))
            and twrec.stopping.alive(int(d.name))]


def stop(w, *signals, gap=0.5) -> float:
    """Send the signals, return how long twrec took to exit after the first."""
    start = time.monotonic()
    for i, sig in enumerate(signals):
        if i:
            time.sleep(gap)
        os.kill(w.pid, sig)
    w.proc.wait(timeout=60)
    w.output = w.proc.stdout.read()
    return time.monotonic() - start


def assert_clean(w, tmp_path):
    assert streamlinks(tmp_path) == [], "streamlink was left running"
    assert twrec.jobs.watcher_pid(w.cfg) is None
    assert not w.cfg.state_file.exists()
    jobs = [j for _, j in twrec.jobs.list_jobs(w.cfg)]
    assert len(jobs) == 2 and all(j["status"] == "ready" and "identifier" in j for j in jobs)  # finalized


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_clean_stop(watcher, tmp_path, sig):
    w = watcher("good")
    assert stop(w, sig) < 2
    assert_clean(w, tmp_path)
    assert "Stopped in" in w.output


def test_streamlink_gets_one_sigint_and_its_time_to_clean_up(watcher, tmp_path):
    w = watcher("slow", stop_timeout=2)
    took = stop(w, signal.SIGTERM)
    assert 2 <= took < 5  # a second SIGINT right away would have ended it at once
    assert "Stopping now (still busy after 2 s)" in w.output
    assert_clean(w, tmp_path)


def test_second_stop_request_stops_now(watcher, tmp_path):
    w = watcher("slow", stop_timeout=30)
    assert stop(w, signal.SIGINT, signal.SIGINT) < 3
    assert "Stopping now (asked to)" in w.output
    assert_clean(w, tmp_path)


def test_streamlink_that_ignores_sigint_is_killed(watcher, tmp_path):
    w = watcher("deaf", stop_timeout=1)
    took = stop(w, signal.SIGTERM)
    assert 6 <= took < 10  # stop_timeout, then 5 s after the second SIGINT
    assert "Killed streamlink of aaa, bbb; what it recorded is kept" in w.output
    assert_clean(w, tmp_path)


def test_third_stop_request_exits_at_once(watcher, tmp_path):
    w = watcher("deaf", stop_timeout=30)
    assert stop(w, signal.SIGINT, signal.SIGINT, signal.SIGINT, gap=0.2) < 2
    assert w.proc.returncode == 130
    assert streamlinks(tmp_path) == []
    assert len(twrec.jobs.list_jobs(w.cfg)) == 2  # finalized by the next run


def test_twrec_stop_command(watcher, tmp_path, capsys):
    w = watcher("slow", stop_timeout=2)
    twrec.cli.cmd_stop(SimpleNamespace(config=str(w.cfg.path), now=False, leftovers=False))
    out = capsys.readouterr().out
    assert f"Stopping twrec run (pid {w.pid})" in out and "Waiting for recording aaa, recording bbb" in out
    assert out.endswith("Stopped\n")
    w.proc.wait(timeout=5)
    assert_clean(w, tmp_path)


def test_twrec_stop_now(watcher, tmp_path):
    w = watcher("slow", stop_timeout=30)
    start = time.monotonic()
    twrec.stopping.stop_watcher(w.cfg, now=True)
    assert time.monotonic() - start < 3
    w.proc.wait(timeout=5)
    assert_clean(w, tmp_path)


def wait_stopping(cfg, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if twrec.stopping.read_state(cfg).get("stopping"):
            return
        time.sleep(0.05)
    raise AssertionError("watcher never entered stopping state")


def test_twrec_stop_now_when_already_stopping_still_finalizes(watcher, tmp_path):
    w = watcher("slow", stop_timeout=30)
    os.kill(w.pid, signal.SIGTERM)
    wait_stopping(w.cfg)
    start = time.monotonic()
    twrec.stopping.stop_watcher(w.cfg, now=True)
    assert time.monotonic() - start < 3
    w.proc.wait(timeout=5)
    assert w.proc.returncode == 0  # must not escalate to stage-3 os._exit(130)
    assert_clean(w, tmp_path)


def test_twrec_stop_when_already_stopping_does_not_escalate(watcher, tmp_path):
    w = watcher("slow", stop_timeout=2)
    os.kill(w.pid, signal.SIGTERM)
    wait_stopping(w.cfg)
    start = time.monotonic()
    twrec.stopping.stop_watcher(w.cfg, now=False)
    took = time.monotonic() - start
    w.proc.wait(timeout=5)
    out = w.proc.stdout.read()
    assert took >= 1.5 and "Stopping now (asked to)" not in out
    assert "Stopping now (still busy after 2 s)" in out
    assert_clean(w, tmp_path)


def test_twrec_stop_now_handles_process_already_gone(watcher, tmp_path, monkeypatch, capsys):
    w = watcher("good")
    real_kill = os.kill
    monkeypatch.setattr(os, "kill", lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()))
    try:
        twrec.stopping.stop_watcher(w.cfg, now=True)
        assert capsys.readouterr().out.strip() == "Stopped"
    finally:
        monkeypatch.setattr(os, "kill", real_kill)
        stop(w, signal.SIGTERM)


def test_twrec_stop_never_signals_another_process(watcher, tmp_path, monkeypatch):
    w = watcher("good")
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        w.cfg.lock_file.write_text(f"{other.pid}\n")  # as if the PID had been reused
        with pytest.raises(SystemExit, match="does not look like the twrec run"):
            twrec.stopping.stop_watcher(w.cfg)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_leftovers_after_kill_9(watcher, tmp_path, capsys):
    w = watcher("good")
    os.kill(w.pid, signal.SIGKILL)
    w.proc.wait()
    assert len(streamlinks(tmp_path)) == 2  # they outlive twrec, as designed
    left = twrec.stopping.leftover_processes(w.cfg)
    assert sorted(p["kind"] for p in left) == ["streamlink", "streamlink"]
    twrec.cli.cmd_status(SimpleNamespace(config=str(w.cfg.path)))
    assert "from an earlier twrec run is still recording rec_aaa_" in capsys.readouterr().out
    twrec.stopping.stop_leftovers(w.cfg)
    assert streamlinks(tmp_path) == [] and twrec.stopping.leftover_processes(w.cfg) == []


# ───────────── what the worker gives up ─────────────


def test_upload_given_up_on_stop_is_not_a_failure(make_cfg, make_job, monkeypatch):
    cfg = make_cfg()
    path = make_job(cfg)
    monkeypatch.setattr(twrec.ia, "ia_remote_files", lambda identifier: {})

    def put(url, data, headers, timeout):
        data.read(1000)
        twrec.util.STOP.set()  # twrec is told to stop in the middle of the upload
        data.read(1000)
        raise AssertionError("the upload went on")

    monkeypatch.setattr(requests, "put", put)
    with pytest.raises(twrec.util.Stopped):
        twrec.upload.process_job(cfg, path, lambda *a: None)
    job = load(path)
    ia = job.get("targets", {}).get("ia", {})
    assert job["status"] == "ready" and ia.get("attempts", 0) == 0 and "error" not in ia and "error" not in job


def test_youtube_upload_given_up_on_stop_keeps_session_and_is_not_a_failure(make_cfg, make_job, monkeypatch):
    cfg = make_cfg(
        'remux_mp4 = false\n[youtube]\nenabled = true\nclient_id = "cid"\nclient_secret = "csec"\n',
        ia="enabled = false",
    )
    cfg.yt_token_file.write_text(json.dumps({"refresh_token": "rt", "client_id": "cid"}))
    path = make_job(cfg)
    monkeypatch.setattr(twrec.youtube, "access_token", lambda cfg, force=False: "tok")

    def request(method, url, headers=None, data=None, **kw):
        if method == "POST":
            return SimpleNamespace(status_code=200, headers={"Location": "https://upload.example/sess"}, text="")
        data.read(1000)
        twrec.util.STOP.set()
        data.read(1000)
        raise AssertionError("the upload went on")

    monkeypatch.setattr(requests, "request", request)
    with pytest.raises(twrec.util.Stopped):
        twrec.upload.process_job(cfg, path, lambda *a: None)
    job = load(path)
    yt = job["targets"]["youtube"]
    assert job["status"] == "ready" and yt.get("attempts", 0) == 0 and "error" not in yt
    assert yt["session"]["url"] == "https://upload.example/sess"


def test_wait_between_retries_ends_on_stop():
    twrec.util.STOP.set()
    start = time.monotonic()
    with pytest.raises(twrec.util.Stopped):
        twrec.util.pause(60)
    assert time.monotonic() - start < 1


def test_child_is_killed_if_its_block_fails():
    with pytest.raises(KeyboardInterrupt):
        with twrec.util.Child([sys.executable, "-c", "import time; time.sleep(30)"]) as p:
            raise KeyboardInterrupt
    assert p.returncode is not None
    assert twrec.util.running_children() == []


def test_stop_children():
    with twrec.util.Child([sys.executable, "-c", "import time; time.sleep(30)"]) as p:
        assert twrec.util.stop_children() == [Path(sys.executable).name]
        p.wait(timeout=5)
    assert p.returncode == -signal.SIGTERM


def test_watcher_pid_comes_from_the_lock_file(make_cfg):
    cfg = make_cfg()
    lock = twrec.util.try_lock(cfg.lock_file)
    try:
        os.write(lock, b"4242\n")
        assert twrec.jobs.watcher_pid(cfg) == 4242
        assert twrec.stopping.lock_holders(cfg.lock_file) in (None, {os.getpid()})
    finally:
        twrec.util.unlock(lock)
    assert twrec.jobs.watcher_pid(cfg) is None


@pytest.mark.parametrize("stopping", [False, True])
def test_remux_stopped_by_twrec_is_not_counted(make_cfg, make_job, monkeypatch, stopping):
    import shutil
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(twrec.jobs, "run", lambda cmd, **kw: SimpleNamespace(returncode=255, stderr=""))
    if stopping:
        twrec.util.STOP.set()
    for _ in range(twrec.jobs.MAX_INTERRUPTED):
        twrec.jobs.remux_only(cfg, path)
    job = load(path)
    if stopping:  # twrec's own stops: tried again on the next run, however often
        assert job["status"] == "ready" and "interrupted" not in job
    else:  # stopped by someone else, again and again: given up on
        assert job["status"] == "attention"


@pytest.mark.parametrize("stopping", [False, True])
def test_remux_sigkilled_during_stop_now_does_not_need_attention(make_cfg, make_job, monkeypatch, stopping):
    import shutil
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(twrec.jobs, "run", lambda cmd, **kw: SimpleNamespace(returncode=-signal.SIGKILL, stderr=""))
    if stopping:
        twrec.util.STOP.set()
    twrec.jobs.remux_only(cfg, path)
    job = load(path)
    if stopping:  # twrec itself SIGKILLed ffmpeg in phase="now": try again next run
        assert job["status"] == "ready" and "interrupted" not in job
    else:  # external SIGKILL / OOM: needs attention
        assert job["status"] == "attention"


def test_signal_does_not_deadlock_while_lock_is_held(make_cfg, monkeypatch):
    import twrec.recorder
    cfg = make_cfg()
    watcher = twrec.recorder.Watcher(cfg, upload=False)
    fds_before = len(os.listdir("/proc/self/fd"))
    seen = []

    def tick():
        # Hold the non-reentrant locks that signal handlers must never contend on
        with watcher.lock, watcher.wake_ev._cond:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.02)
        deadline = time.monotonic() + 2
        while not watcher.stop_ev.is_set() and time.monotonic() < deadline:
            time.sleep(0.01)
        seen.append(watcher.stop_ev.is_set())

    monkeypatch.setattr(watcher, "_tick", tick)
    watcher.run()
    assert seen == [True]
    assert len(os.listdir("/proc/self/fd")) == fds_before


def test_stop_timeout_zero_does_not_coalesce_sigints(watcher, tmp_path):
    w = watcher("slow", stop_timeout=0)
    assert stop(w, signal.SIGTERM) < 3  # 0.3 s grace lets slow streamlink handle the 1st SIGINT before the 2nd
    assert "Killed streamlink" not in w.output
    assert_clean(w, tmp_path)


def test_twitch_check_stops_between_batches(monkeypatch):
    import twrec.recorder
    calls = []

    def post(self, ops):
        calls.append(len(ops))
        twrec.util.STOP.set()
        return [{"data": {"user": None}} for _ in ops]

    monkeypatch.setattr(twrec.recorder.Twitch, "_post", post)
    tw = twrec.recorder.Twitch(None)
    with pytest.raises(twrec.util.Stopped):
        tw.check([f"ch{i}" for i in range(twrec.recorder.GQL_BATCH * 2)])
    assert len(calls) == 1


def test_request_stop_sets_global_stop_immediately(make_cfg):
    import twrec.recorder
    w = twrec.recorder.Watcher(make_cfg(), upload=False)
    assert not twrec.util.STOP.is_set()
    w.request_stop()
    assert twrec.util.STOP.is_set() and w.stop_ev.is_set()


def test_maybe_verify_stops_between_entries(make_cfg, monkeypatch):
    cfg = make_cfg()
    twrec.jobs._verify_queue(cfg, lambda q: q.update({
        str(cfg.output_dir / "a.ts"): {"identifier": "a", "file": "a.ts", "md5": "0" * 32, "uploaded": 0, "next_check": 0},
        str(cfg.output_dir / "b.ts"): {"identifier": "b", "file": "b.ts", "md5": "0" * 32, "uploaded": 0, "next_check": 0},
    }))
    seen = []

    def remote_md5(ident, name):
        seen.append(ident)
        twrec.util.STOP.set()
        return ""

    monkeypatch.setattr(twrec.ia, "ia_remote_md5", remote_md5)
    with pytest.raises(twrec.util.Stopped):
        twrec.upload.maybe_verify(cfg)
    assert len(seen) == 1


def test_maybe_derive_stops_between_items(make_cfg, monkeypatch):
    cfg = make_cfg(ia="derive_delay = 0")
    twrec.jobs._derive_queue(cfg, lambda q: q.update({"a": 0, "b": 0}))
    seen = []

    def post(url, json, headers, timeout):
        seen.append(json["identifier"])
        twrec.util.STOP.set()
        return SimpleNamespace(content=b'{"success": true}', status_code=200, text="", json=lambda: {"success": True})

    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(twrec.util.Stopped):
        twrec.ia.maybe_derive(cfg)
    assert len(seen) == 1


def test_process_job_stops_before_remote_check_when_md5_cached(make_cfg, make_job, monkeypatch):
    cfg = make_cfg()
    path = make_job(cfg)
    twrec.jobs.finalize_job(cfg, path, load(path))
    job = load(path)
    media = path.parent / job["file"]
    st = media.stat()
    job.update(md5="0" * 32, md5_of=[media.name, st.st_size, st.st_mtime_ns])
    twrec.util.write_json(path, job)
    called = []
    monkeypatch.setattr(twrec.ia, "ia_remote_files", lambda ident: called.append(ident) or {})
    twrec.util.STOP.set()
    with pytest.raises(twrec.util.Stopped):
        twrec.upload.process_job(cfg, path, lambda *a: None)
    assert called == [] and load(path)["status"] == "ready"


def test_ia_upload_error_during_stop_raises_stopped(make_cfg, make_job, monkeypatch):
    cfg = make_cfg()
    path = make_job(cfg)
    monkeypatch.setattr(twrec.ia, "ia_remote_files", lambda ident: {})

    def put(url, data, headers, timeout):
        twrec.util.STOP.set()
        raise requests.ConnectionError("aborted")

    monkeypatch.setattr(requests, "put", put)
    with pytest.raises(twrec.util.Stopped):
        twrec.upload.process_job(cfg, path, lambda *a: None)
    job = load(path)
    assert job["status"] == "ready" and job.get("targets", {}).get("ia", {}).get("attempts", 0) == 0


def test_hashing_given_up_on_stop_resets_job_and_is_not_a_failure(make_cfg, make_job, monkeypatch):
    cfg = make_cfg()
    path = make_job(cfg)
    monkeypatch.setattr(twrec.ia, "HASH_CHUNK", 30_000)
    seen = []

    def progress(done, total):
        seen.append(done)
        if done > 0:
            twrec.util.STOP.set()

    with pytest.raises(twrec.util.Stopped):
        twrec.upload.process_job(cfg, path, progress)
    assert seen == [0, 30_000]
    job = load(path)
    ia = job.get("targets", {}).get("ia", {})
    assert job["status"] == "ready" and "md5" not in job and "md5_of" not in job
    assert ia.get("attempts", 0) == 0 and "error" not in ia and "error" not in job


def test_watcher_waiting_reports_hashing(make_cfg):
    import threading
    import twrec.recorder
    w = twrec.recorder.Watcher(make_cfg(), upload=True)
    ev = threading.Event()
    w.worker_thread = threading.Thread(target=ev.wait, daemon=True)
    w.worker_thread.start()
    try:
        w.upload_state = {"phase": "hashing", "file": "big.mp4", "sent": 10, "total": 100}
        assert w._waiting([]) == ["hashing of big.mp4"]
    finally:
        ev.set()
        w.worker_thread.join(timeout=2)


def test_remux_keyboard_interrupt_cleans_up_tmp(make_cfg, make_job, monkeypatch):
    import shutil
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    src = path.parent / load(path)["file"]
    tmp = twrec.jobs.remux_tmp(src)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")

    def run_interrupt(cmd, **kw):
        tmp.write_bytes(b"partial")
        raise KeyboardInterrupt

    monkeypatch.setattr(twrec.jobs, "run", run_interrupt)
    with pytest.raises(KeyboardInterrupt):
        twrec.jobs.remux(src)
    assert not tmp.exists()


def test_cli_stopping_terminates_child_on_sigterm():
    script = """
import sys, time
from twrec.stopping import cli_stopping
from twrec.util import Child, Stopped
with cli_stopping():
    with Child([sys.executable, "-c", "import time; time.sleep(30)"]) as p:
        print(p.pid, flush=True)
        p.wait()
"""
    proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    child_pid = None
    try:
        child_pid = int(proc.stdout.readline())
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)
        assert not twrec.stopping.alive(child_pid)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if child_pid and twrec.stopping.alive(child_pid):
            os.kill(child_pid, signal.SIGKILL)


def test_leftovers_detected_when_output_dir_is_symlink(tmp_path):
    real_out = tmp_path / "nas_recordings"
    real_out.mkdir()
    (tmp_path / "recordings").symlink_to(real_out)
    (tmp_path / "config.toml").write_text("remux_mp4 = false\nstop_timeout = 1\n")
    cfg = twrec.config.Config(tmp_path / "config.toml")
    script = tmp_path / "bin" / "streamlink"
    script.parent.mkdir()
    script.write_text(FAKE_STREAMLINK)
    script.chmod(0o755)
    out_file = cfg.output_dir / "aaa" / "rec_aaa_1.ts"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    p = subprocess.Popen([str(script), "--output", str(out_file)],
                         env={**os.environ, "MODE": "good"}, start_new_session=True)
    try:
        deadline = time.monotonic() + 5
        while not out_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        left = twrec.stopping.leftover_processes(cfg)
        assert [x["pid"] for x in left] == [p.pid]
        twrec.stopping.stop_leftovers(cfg)
        p.wait(timeout=5)
        assert twrec.stopping.leftover_processes(cfg) == []
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()


def test_leftover_processes_ignores_running_twrec_cli_child(make_cfg, monkeypatch):
    cfg = make_cfg()
    media = str(cfg.output_dir / "foo" / "rec_1.ts")
    fake_procs = {
        100: ["/usr/bin/python", "/usr/bin/twrec", "upload"],
        101: ["/usr/bin/ffmpeg", "-i", media, media + ".part.mp4"],
        200: ["/usr/bin/python", "-m", "twrec", "resolve", "rec_1"],
        201: ["/usr/bin/ffprobe", "-i", media],
        301: ["/usr/bin/ffmpeg", "-i", media, media + ".part.mp4"],  # orphan (ppid=1)
    }
    fake_ppids = {101: 100, 201: 200, 301: 1}
    monkeypatch.setattr(Path, "glob", lambda self, pat: [Path(f"/proc/{p}") for p in fake_procs] if str(self) == "/proc" else [])
    monkeypatch.setattr(twrec.stopping, "cmdline", lambda pid: fake_procs.get(pid, []))
    monkeypatch.setattr(twrec.stopping, "ppid", lambda pid: fake_ppids.get(pid))
    monkeypatch.setattr(twrec.stopping, "watcher_pid", lambda c: None)
    left = twrec.stopping.leftover_processes(cfg)
    assert [x["pid"] for x in left] == [301]


def test_keys_exits_cleanly_on_eof(monkeypatch):
    import pty, threading
    master, slave = pty.openpty()
    try:
        keys = twrec.stopping.Keys(lambda: None)
        keys.fd = slave
        monkeypatch.setattr(keys, "_foreground", lambda: True)
        t = threading.Thread(target=keys._run, daemon=True)
        t.start()
        os.close(master)
        master = None
        t.join(timeout=2)
        assert not t.is_alive()
    finally:
        if master is not None:
            os.close(master)
        os.close(slave)


def test_serve_web_stops_cleanly_on_sigterm(make_cfg):
    import socket
    cfg = make_cfg()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    script = (
        "import logging, sys; from pathlib import Path; "
        "logging.basicConfig(level=logging.INFO, format='%(message)s'); "
        "from twrec.config import Config; from twrec.web import serve_web; "
        "serve_web(Config(Path(sys.argv[1])), '127.0.0.1', int(sys.argv[2]))"
    )
    proc = subprocess.Popen([sys.executable, "-c", script, str(cfg.path), str(port)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                assert proc.poll() is None, proc.stdout.read()
                time.sleep(0.05)
        else:
            raise AssertionError("web server did not start")
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)
        out = proc.stdout.read()
        assert proc.returncode == 0 and "Status page stopped" in out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
