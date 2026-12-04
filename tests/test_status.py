"""The states shown by `twrec files`, `twrec status` and the status page, with uploads on or off."""

import json
from types import SimpleNamespace

import pytest

import twrec.cli
import twrec.ia
import twrec.jobs
import twrec.recorder
import twrec.util
import twrec.web
from conftest import load


@pytest.fixture
def make_state(make_cfg, make_job):
    """One job with the given status, on a channel with uploads on or off, plus its history entry."""
    def make(status, upload_on):
        cfg = make_cfg()
        cfg.channels_file.write_text("foo\n" if upload_on else "foo no-upload\n")
        path = make_job(cfg, status=status, identifier="item")
        cfg.history_file.write_text(json.dumps({"login": "foo", "identifier": "item", "file": "rec_1.ts"}) + "\n")
        return cfg, path

    return make


def status_output(cfg, capsys) -> str:
    capsys.readouterr()
    twrec.cli.cmd_status(SimpleNamespace(config=str(cfg.path)))
    return capsys.readouterr().out


@pytest.mark.parametrize("status, upload_on, shown", [
    ("ready", False, "held"), ("failed", False, "held"),
    ("remuxing", False, "remuxing"), ("hashing", False, "hashing"), ("uploading", False, "uploading"),
    ("ready", True, "ready"), ("failed", True, "failed"),
    ("remuxing", True, "remuxing"), ("hashing", True, "hashing"), ("uploading", True, "uploading"),
    ("attention", True, "attention"), ("attention", False, "attention"),  # not hidden by uploads being off
])
def test_every_view_agrees(make_state, capsys, status, upload_on, shown):
    cfg, path = make_state(status, upload_on)
    held = shown == "held"

    (entry,) = twrec.jobs.local_files(cfg)
    assert entry["status"] == ("queued" if shown == "ready" else shown)
    (file,) = twrec.web.web_files(cfg)["files"]
    assert file["status"] == entry["status"]
    assert file["busy"] == (status in ("remuxing", "hashing", "uploading"))

    page = twrec.web.web_snapshot(cfg)
    (queued,) = page["queue"]
    assert (queued["held"], queued["status"]) == (held, status)
    (history,) = page["history"]
    assert history["upload"] == shown

    out = status_output(cfg, capsys)
    queued = upload_on and status not in ("failed", "attention")
    failed = upload_on and status == "failed"
    assert f"Queued: {queued:d}, failed (will retry): {failed:d}, held locally (upload off): {held:d}\n" in out
    assert ("‖ rec_1.ts" in out) == held
    assert (f"… rec_1.ts  ({status}; uploads off for foo)" in out) == (
        not upload_on and status in ("remuxing", "hashing", "uploading"))
    assert ("Needs attention" in out) == ("! rec_1.ts" in out) == (status == "attention")


def test_every_view_says_why_a_file_needs_attention(make_state, capsys):
    cfg, path = make_state("attention", True)
    reason = "packets do not match " + "x" * 300
    twrec.util.write_json(path, {**load(path), "error": reason})
    page = twrec.web.web_snapshot(cfg)
    assert page["queue"][0]["error"] == page["history"][0]["error"] == reason
    assert twrec.web.web_files(cfg)["files"][0]["error"] == reason
    assert f"! rec_1.ts  {reason}\n" in status_output(cfg, capsys)
    twrec.cli.cmd_files(SimpleNamespace(config=str(cfg.path), channels=[], date=None))
    assert reason in capsys.readouterr().out


def test_current_upload_is_listed_once_after_uploads_are_turned_off(make_state, capsys, monkeypatch):
    cfg, path = make_state("uploading", False)
    monkeypatch.setattr(twrec.cli, "watcher_pid", lambda cfg: 123)
    twrec.util.write_json(cfg.state_file, {"upload_enabled": True, "upload": {
        "file": "rec_1.ts", "identifier": "item", "sent": 50, "total": 100}})
    out = status_output(cfg, capsys)
    assert "Uploading: rec_1.ts  50.0%" in out
    assert out.count("rec_1.ts") == 1
    assert "held locally (upload off): 0" in out


@pytest.mark.parametrize("finalized", [True, False])  # False: left over from an interrupted recording
def test_job_is_listed_exactly_once_while_remuxing_and_uploading(
        make_cfg, make_job, capsys, monkeypatch, finalized):
    cfg = make_cfg("remux_mp4 = true")
    cfg.channels_file.write_text("foo\n")
    path = make_job(cfg)
    if finalized:
        twrec.jobs.finalize_job(cfg, path, load(path))
    for module in (twrec.cli, twrec.web):
        monkeypatch.setattr(module, "watcher_pid", lambda cfg: 123)
    watcher = twrec.recorder.Watcher(cfg, upload=True)
    monkeypatch.setattr(watcher.stop_ev, "wait", lambda timeout: watcher.stop_ev.set())
    seen = {}

    def look(step):
        watcher.write_state()
        seen[step] = status_output(cfg, capsys), twrec.web.web_snapshot(cfg)

    def remux(src, lock):
        look("remuxing")
        tmp = twrec.jobs.remux_tmp(src)
        tmp.write_bytes(src.read_bytes())
        return tmp

    def ia_upload(cfg, identifier, media, meta, progress, md5, name):
        look("started")
        size = media.stat().st_size
        progress(size // 2, size)
        look("uploading")

    monkeypatch.setattr(twrec.jobs, "remux", remux)
    monkeypatch.setattr(twrec.ia, "ia_upload", ia_upload)
    monkeypatch.setattr(twrec.ia, "ia_remote_files", lambda identifier: {})
    watcher.worker()

    out, page = seen["remuxing"]
    assert "Uploading:" not in out and out.count("foo-2026-01-02.ts") == 1
    assert page["upload"] is None and [j["status"] for j in page["queue"]] == ["remuxing"]

    for step, percent in (("started", "0.0%"), ("uploading", "50.0%")):
        out, page = seen[step]
        assert f"Uploading: foo-2026-01-02.mp4  {percent}" in out
        assert "archive.org/details/foo-2026-01-02\n" in out
        assert out.count("foo-2026-01-02.mp4") == 1 and "Queued: 0," in out
        # The page hides the queue entry whose file is the current upload's
        assert [j["file"] for j in page["queue"]] == [page["upload"]["file"]] == ["foo-2026-01-02.mp4"]
        assert page["upload"]["total"] > 0  # or the page would not show the upload either
    assert watcher.upload_state is None and not path.exists()


def test_job_shows_hashing_progress_in_status_and_web(make_cfg, make_job, capsys, monkeypatch):
    cfg = make_cfg()
    cfg.channels_file.write_text("foo\n")
    path = make_job(cfg)
    for module in (twrec.cli, twrec.web):
        monkeypatch.setattr(module, "watcher_pid", lambda cfg: 123)
    watcher = twrec.recorder.Watcher(cfg, upload=True)
    monkeypatch.setattr(watcher.stop_ev, "wait", lambda timeout: watcher.stop_ev.set())
    seen = {}

    def look(step):
        watcher.write_state()
        seen[step] = (status_output(cfg, capsys), twrec.web.web_snapshot(cfg), twrec.web.web_files(cfg)["files"])

    def fake_md5(media, progress=None):
        size = media.stat().st_size
        if progress:
            progress(0, size)
            progress(size // 2, size)
        look("hashing")
        if progress:
            progress(size, size)
        return "0" * 32

    def ia_upload(cfg, identifier, media, meta, progress, md5, name):
        size = media.stat().st_size
        progress(size // 2, size)
        look("uploading")

    monkeypatch.setattr(twrec.upload, "file_md5", fake_md5)
    monkeypatch.setattr(twrec.ia, "ia_upload", ia_upload)
    monkeypatch.setattr(twrec.ia, "ia_remote_files", lambda identifier: {})
    watcher.worker()

    out, page, files = seen["hashing"]
    assert "Preparing (MD5): foo-2026-01-02.ts" in out
    assert "50.0%" in out and "[██████████░░░░░░░░░░]" in out and "/s" in out
    assert "Uploading:" not in out and out.count("foo-2026-01-02.ts") == 1 and "Queued: 0," in out
    assert page["upload"]["phase"] == "hashing" and page["upload"]["sent"] == page["upload"]["total"] // 2
    assert page["upload"]["rate"] and page["upload"]["rate"] > 0
    assert [j["status"] for j in page["queue"]] == ["hashing"]
    assert files[0]["status"] == "hashing" and files[0]["busy"] is True

    out, page, _ = seen["uploading"]
    assert "Uploading: foo-2026-01-02.ts  50.0%" in out
    assert page["upload"]["phase"] == "uploading"
    assert watcher.upload_state is None and not path.exists()


# ───────────── interrupted jobs ─────────────


def run_worker_once(cfg, monkeypatch):
    watcher = twrec.recorder.Watcher(cfg, upload=True)
    monkeypatch.setattr(watcher.stop_ev, "wait", lambda timeout: watcher.stop_ev.set())
    watcher.worker()


@pytest.mark.parametrize("status", ["remuxing", "hashing", "uploading"])
def test_worker_resets_an_interrupted_job_when_uploads_are_off(make_state, monkeypatch, status):
    cfg, path = make_state(status, False)
    run_worker_once(cfg, monkeypatch)
    assert load(path)["status"] == "ready"
    assert twrec.jobs.local_files(cfg)[0]["status"] == "held"


@pytest.mark.parametrize("status", ["remuxing", "hashing", "uploading"])
def test_worker_leaves_a_job_alone_that_is_still_being_processed(make_state, monkeypatch, status):
    cfg, path = make_state(status, False)
    before = path.read_bytes()
    lock = twrec.util.try_lock(twrec.jobs.lock_path(path))
    try:
        run_worker_once(cfg, monkeypatch)
    finally:
        twrec.util.unlock(lock)
    assert path.read_bytes() == before


@pytest.mark.parametrize("status", ["recording", "ready", "failed"])
def test_reset_only_touches_interrupted_jobs(make_state, status):
    cfg, path = make_state(status, False)
    before = path.read_bytes()
    twrec.jobs.reset_interrupted(path)
    assert path.read_bytes() == before


def test_reset_does_not_bring_back_a_finished_job(make_state):
    cfg, path = make_state("uploading", False)
    path.unlink()  # finished after it was listed
    twrec.jobs.reset_interrupted(path)
    assert not path.exists()
