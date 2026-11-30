"""Upload retries, the verify queue (MD5 check against IA) and deletion of local copies."""

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

import twrec.cli
import twrec.ia
import twrec.jobs
import twrec.util
from conftest import MEDIA, load

MD5 = hashlib.md5(MEDIA).hexdigest()


def no_progress(sent, total):
    pass


@pytest.fixture
def uploads(monkeypatch):
    """Replace ia_upload; set .error to make uploads fail."""
    u = SimpleNamespace(error=None, names=[])

    def ia_upload(cfg, identifier, media, meta, progress, md5):
        u.names.append(media.name)
        if u.error:
            raise RuntimeError(u.error)

    monkeypatch.setattr(twrec.ia, "ia_upload", ia_upload)
    return u


@pytest.fixture
def remote(monkeypatch):
    """Replace the IA lookup; .md5 is what IA reports ("" = not listed yet, None = lookup failed)."""
    r = SimpleNamespace(md5=MD5, calls=0)

    def ia_remote_md5(identifier, name):
        r.calls += 1
        return r.md5

    monkeypatch.setattr(twrec.ia, "ia_remote_md5", ia_remote_md5)
    return r


# ───────────── job retries ─────────────


def test_failed_uploads_back_off(make_cfg, make_job, clock, uploads):
    cfg = make_cfg()
    path = make_job(cfg)
    uploads.error = "boom"
    for attempt, delay in enumerate([300, 600, 1200, 2400, 4800, 9600, 19200, 21600, 21600], 1):
        assert twrec.ia.process_job(cfg, path, no_progress)
        job = load(path)
        assert (job["status"], job["attempts"], job["error"]) == ("failed", attempt, "boom")
        assert job["next_try"] == clock.now + delay
        clock.now += delay - 1
        assert not twrec.ia.process_job(cfg, path, no_progress)  # not due yet
        clock.now += 1
    assert len(uploads.names) == 9

    uploads.error = None
    assert twrec.ia.process_job(cfg, path, no_progress)
    assert not path.exists()


def test_retry_ignores_the_backoff(make_cfg, make_job, clock, uploads):
    cfg = make_cfg()
    path = make_job(cfg)
    uploads.error = "boom"
    twrec.ia.process_job(cfg, path, no_progress)
    uploads.error = None
    assert not twrec.ia.process_job(cfg, path, no_progress)
    assert twrec.ia.process_job(cfg, path, no_progress, retry=True)
    assert not path.exists()


@pytest.mark.parametrize("retry, uploaded", [(False, 0), (True, 2)])
def test_upload_command_retry_flag(make_cfg, make_job, clock, uploads, monkeypatch, retry, uploaded):
    cfg = make_cfg()
    for name in ("rec_1", "rec_2"):
        make_job(cfg, name, status="failed", next_try=clock.now + 999)
    monkeypatch.setattr(twrec.cli, "maybe_derive", lambda *a, **k: None)
    monkeypatch.setattr(twrec.cli, "maybe_verify", lambda *a, **k: None)
    twrec.cli.cmd_upload(SimpleNamespace(config=str(cfg.path), retry=retry))
    assert len(uploads.names) == uploaded


def test_upload_retry_does_not_resurrect_a_job_the_watcher_finished(
        make_cfg, make_job, clock, uploads, monkeypatch):
    cfg = make_cfg()
    path = make_job(cfg, status="failed", next_try=clock.now + 999)
    stale = twrec.jobs.list_jobs(cfg)
    assert twrec.ia.process_job(cfg, path, no_progress, retry=True)  # the watcher, after we listed the jobs
    assert not path.exists()

    monkeypatch.setattr(twrec.cli, "list_jobs", lambda cfg: stale)
    monkeypatch.setattr(twrec.cli, "maybe_derive", lambda *a, **k: None)
    monkeypatch.setattr(twrec.cli, "maybe_verify", lambda *a, **k: None)
    twrec.cli.cmd_upload(SimpleNamespace(config=str(cfg.path), retry=True))
    assert not path.exists()
    assert len(uploads.names) == 1


def test_upload_retry_leaves_a_job_locked_by_another_process_alone(
        make_cfg, make_job, clock, uploads, monkeypatch):
    cfg = make_cfg()
    path = make_job(cfg, status="failed", next_try=clock.now + 999)
    before = path.read_bytes()
    monkeypatch.setattr(twrec.cli, "maybe_derive", lambda *a, **k: None)
    monkeypatch.setattr(twrec.cli, "maybe_verify", lambda *a, **k: None)
    lock = twrec.util.try_lock(twrec.jobs.lock_path(path))
    try:
        twrec.cli.cmd_upload(SimpleNamespace(config=str(cfg.path), retry=True))
    finally:
        twrec.util.unlock(lock)
    assert path.read_bytes() == before
    assert uploads.names == []


# ───────────── HTTP retries ─────────────


def response(status=200, etag=MD5):
    return SimpleNamespace(status_code=status, headers={"ETag": f'"{etag}"'}, text="body")


@pytest.fixture
def put(monkeypatch, tmp_path, make_cfg, clock):
    """Run ia_upload against a list of canned results; returns the number of requests made."""
    media = tmp_path / "a.ts"
    media.write_bytes(MEDIA)
    cfg = make_cfg()

    def run(*results):
        run.calls = 0

        def fake_put(url, data, headers, timeout):
            result = results[min(run.calls, len(results) - 1)]
            run.calls += 1
            assert headers["Content-MD5"] == MD5
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(requests, "put", fake_put)
        twrec.ia.ia_upload(cfg, "item", media, {"title": "t"}, no_progress, MD5)

    return run


def test_http_upload_retries_temporary_errors(put, clock):
    put(response(503), requests.ConnectionError("down"), response(etag="0" * 32), response())
    assert put.calls == 4
    assert clock.sleeps == [30, 60, 90]


def test_http_upload_gives_up_after_six_attempts(put, clock):
    with pytest.raises(RuntimeError, match="HTTP 503"):
        put(response(503))
    assert put.calls == 6
    assert clock.sleeps == [30, 60, 90, 120, 150]  # no wait after the last attempt


def test_http_upload_does_not_retry_permission_errors(put):
    with pytest.raises(RuntimeError, match="HTTP 403"):
        put(response(403))
    assert put.calls == 1


# ───────────── MD5 verification ─────────────


@pytest.fixture
def uploaded(make_cfg, make_job, clock, uploads):
    """Upload one recording; returns (cfg, job path, media path)."""
    def run(ia="keep_hours = 1"):
        cfg = make_cfg(ia=ia)
        path = make_job(cfg)
        assert twrec.ia.process_job(cfg, path, no_progress)
        (key, entry), = twrec.jobs._verify_queue(cfg).items()
        assert entry["md5"] == MD5
        return cfg, path, Path(key)

    return run


def test_local_copy_is_deleted_only_once_verified_and_old_enough(uploaded, clock, remote):
    cfg, path, media = uploaded()
    twrec.ia.maybe_verify(cfg)
    assert remote.calls == 0  # first check is not due yet

    clock.now += twrec.ia.VERIFY_FIRST
    twrec.ia.maybe_verify(cfg)
    assert remote.calls == 1 and media.exists()
    assert twrec.jobs._verify_queue(cfg)[str(media)]["verified"]

    clock.now += 3600
    twrec.ia.maybe_verify(cfg)
    assert remote.calls == 1 and not media.exists()
    assert twrec.jobs._verify_queue(cfg) == {}


@pytest.mark.parametrize("answer", ["", None])
def test_unverified_copy_is_never_deleted(uploaded, clock, remote, answer):
    cfg, path, media = uploaded("keep_hours = 0")
    remote.md5 = answer
    clock.now += 30 * 86400
    twrec.ia.maybe_verify(cfg)
    twrec.ia.maybe_verify(cfg)
    assert remote.calls == 1  # the next check waits for VERIFY_RETRY
    clock.now += twrec.ia.VERIFY_RETRY
    twrec.ia.maybe_verify(cfg)
    assert remote.calls == 2
    assert media.exists() and str(media) in twrec.jobs._verify_queue(cfg)


def test_md5_mismatch_keeps_the_file_and_uploads_it_again(uploaded, clock, remote, uploads):
    cfg, path, media = uploaded("keep_hours = 0")
    remote.md5 = "0" * 32
    twrec.ia.maybe_verify(cfg, check_now=True)
    assert media.exists()
    assert twrec.jobs._verify_queue(cfg) == {}
    job = load(path)
    assert (job["status"], job["attempts"], job["file"]) == ("ready", 0, media.name)

    assert twrec.ia.process_job(cfg, path, no_progress)
    assert uploads.names == [media.name] * 2  # same name, so it replaces the bad copy on IA


def test_verified_copy_is_kept_when_deletion_is_off(uploaded, clock, remote):
    cfg, path, media = uploaded("keep_hours = 0\ndelete_after_upload = false")
    twrec.ia.maybe_verify(cfg, check_now=True)
    assert media.exists()
    assert twrec.jobs._verify_queue(cfg) == {}


@pytest.mark.parametrize("new", [b"new" * 50_000, b"n" * len(MEDIA)])  # the latter has the same size
@pytest.mark.parametrize("verified_before", [False, True])
def test_another_file_at_the_path_of_an_uploaded_one_is_not_deleted(
        uploaded, clock, remote, new, verified_before):
    cfg, path, media = uploaded()
    if verified_before:
        twrec.ia.maybe_verify(cfg, check_now=True)
    media.unlink()
    media.write_bytes(new)
    clock.now += 3600
    twrec.ia.maybe_verify(cfg, check_now=True)
    assert media.read_bytes() == new
    assert twrec.jobs._verify_queue(cfg) == {}


@pytest.mark.parametrize("has_md5_of", [True, False])
def test_uploaded_copy_with_a_different_mtime_is_still_deleted(uploaded, clock, remote, has_md5_of):
    cfg, path, media = uploaded("keep_hours = 0")
    if not has_md5_of:
        twrec.jobs._verify_queue(cfg, lambda q: q[str(media)]["job"].pop("md5_of"))
    os.utime(media, (1, 1))
    twrec.ia.maybe_verify(cfg, check_now=True)
    assert not media.exists()
    assert twrec.jobs._verify_queue(cfg) == {}


def test_uploaded_copy_removed_by_hand_is_dropped_from_the_queue(uploaded, clock, remote):
    cfg, path, media = uploaded("keep_hours = 0")
    media.unlink()
    twrec.ia.maybe_verify(cfg, check_now=True)
    assert twrec.jobs._verify_queue(cfg) == {}


def test_md5_mismatch_does_not_upload_another_file_at_the_same_path(uploaded, clock, remote):
    cfg, path, media = uploaded()
    media.unlink()
    media.write_bytes(b"new")
    remote.md5 = "0" * 32
    twrec.ia.maybe_verify(cfg, check_now=True)
    assert media.read_bytes() == b"new"
    assert not path.exists()
    assert twrec.jobs._verify_queue(cfg) == {}


def test_new_recording_avoids_the_path_of_a_removed_upload(uploaded, make_job, clock, remote):
    cfg, path, media = uploaded()
    media.unlink()
    cfg.parts_file.unlink()  # so the next recording gets the same part number, and so the same name
    path = make_job(cfg, "rec_2")
    new = twrec.jobs.prepare_job(cfg, path, load(path))
    assert new.name == "foo-2026-01-02_2.ts"

    clock.now += 3600
    twrec.ia.maybe_verify(cfg, check_now=True)
    assert new.read_bytes() == MEDIA  # same content, but it was never uploaded itself


@pytest.mark.parametrize("files, expected", [
    ([{"name": "a.ts", "md5": "ABC"}], "abc"),
    ([{"name": "b.ts", "md5": "abc"}], ""),
    ([], ""),
])
def test_remote_md5_lookup(monkeypatch, files, expected):
    r = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"result": files})
    monkeypatch.setattr(requests, "get", lambda *a, **k: r)
    assert twrec.ia.ia_remote_md5("item", "a.ts") == expected


def test_remote_md5_lookup_failure_is_not_reported_as_missing(monkeypatch):
    def fail(*args, **kwargs):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(requests, "get", fail)
    assert twrec.ia.ia_remote_md5("item", "a.ts") is None
