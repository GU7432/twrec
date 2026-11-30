"""The states shown by `twrec files`, `twrec status` and the status page, with uploads on or off."""

import json
from types import SimpleNamespace

import pytest

import twrec.cli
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
    ("remuxing", False, "remuxing"), ("uploading", False, "uploading"),
    ("ready", True, "ready"), ("failed", True, "failed"),
    ("remuxing", True, "remuxing"), ("uploading", True, "uploading"),
])
def test_every_view_agrees(make_state, capsys, status, upload_on, shown):
    cfg, path = make_state(status, upload_on)
    held = shown == "held"

    (entry,) = twrec.jobs.local_files(cfg)
    assert entry["status"] == ("queued" if shown == "ready" else shown)
    (file,) = twrec.web.web_files(cfg)["files"]
    assert file["status"] == entry["status"]

    page = twrec.web.web_snapshot(cfg)
    (queued,) = page["queue"]
    assert (queued["held"], queued["status"]) == (held, status)
    (history,) = page["history"]
    assert history["upload"] == shown

    out = status_output(cfg, capsys)
    queued = upload_on and status != "failed"
    failed = upload_on and status == "failed"
    assert f"Queued: {queued:d}, failed (will retry): {failed:d}, held locally (upload off): {held:d}\n" in out
    assert ("‖ rec_1.ts" in out) == held
    assert (f"… rec_1.ts  ({status}; uploads off for foo)" in out) == (not upload_on and not held)


def test_current_upload_is_listed_once_after_uploads_are_turned_off(make_state, capsys, monkeypatch):
    cfg, path = make_state("uploading", False)
    monkeypatch.setattr(twrec.cli, "watcher_pid", lambda cfg: 123)
    twrec.util.write_json(cfg.state_file, {"upload_enabled": True, "upload": {
        "file": "rec_1.ts", "identifier": "item", "sent": 50, "total": 100}})
    out = status_output(cfg, capsys)
    assert "Uploading: rec_1.ts  50.0%" in out
    assert out.count("rec_1.ts") == 1
    assert "held locally (upload off): 0" in out


# ───────────── interrupted jobs ─────────────


def run_worker_once(cfg, monkeypatch):
    watcher = twrec.recorder.Watcher(cfg, upload=True)
    monkeypatch.setattr(watcher.stop_ev, "wait", lambda timeout: watcher.stop_ev.set())
    watcher.worker()


@pytest.mark.parametrize("status", ["remuxing", "uploading"])
def test_worker_resets_an_interrupted_job_when_uploads_are_off(make_state, monkeypatch, status):
    cfg, path = make_state(status, False)
    run_worker_once(cfg, monkeypatch)
    assert load(path)["status"] == "ready"
    assert twrec.jobs.local_files(cfg)[0]["status"] == "held"


@pytest.mark.parametrize("status", ["remuxing", "uploading"])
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
