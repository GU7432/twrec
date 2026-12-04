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
import twrec.upload
import twrec.util
from conftest import MEDIA, load

MD5 = hashlib.md5(MEDIA).hexdigest()


def no_progress(sent, total):
    pass


def ia_state(path):
    return load(path)["targets"]["ia"]


@pytest.fixture
def uploads(monkeypatch):
    """Replace ia_upload; set .error to make uploads fail. .files is what IA lists in the item
    before the upload (None = lookup failed)."""
    u = SimpleNamespace(error=None, names=[], files={})

    def ia_upload(cfg, identifier, media, meta, progress, md5, name):
        u.names.append(name)
        if u.error:
            raise RuntimeError(u.error)

    monkeypatch.setattr(twrec.ia, "ia_upload", ia_upload)
    monkeypatch.setattr(twrec.ia, "ia_remote_files", lambda identifier: u.files)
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
        assert twrec.upload.process_job(cfg, path, no_progress)
        job = load(path)
        state = job["targets"]["ia"]
        assert job["status"] == "ready"
        assert (state["status"], state["attempts"], state["error"]) == ("failed", attempt, "boom")
        assert state["next_try"] == clock.now + delay
        clock.now += delay - 1
        assert not twrec.upload.process_job(cfg, path, no_progress)  # not due yet
        clock.now += 1
    assert len(uploads.names) == 9

    uploads.error = None
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert not path.exists()


def test_retry_ignores_the_backoff(make_cfg, make_job, clock, uploads):
    cfg = make_cfg()
    path = make_job(cfg)
    uploads.error = "boom"
    twrec.upload.process_job(cfg, path, no_progress)
    uploads.error = None
    assert not twrec.upload.process_job(cfg, path, no_progress)
    assert twrec.upload.process_job(cfg, path, no_progress, retry=True)
    assert not path.exists()


@pytest.mark.parametrize("retry, uploaded", [(False, 0), (True, 2)])
def test_upload_command_retry_flag(make_cfg, make_job, clock, uploads, monkeypatch, retry, uploaded):
    cfg = make_cfg()
    for name in ("rec_1", "rec_2"):
        make_job(cfg, name, status="failed", next_try=clock.now + 999)
    monkeypatch.setattr(twrec.cli, "housekeeping", lambda *a, **k: None)
    twrec.cli.cmd_upload(SimpleNamespace(config=str(cfg.path), retry=retry, target=None))
    assert len(uploads.names) == uploaded


def test_upload_retry_does_not_resurrect_a_job_the_watcher_finished(
        make_cfg, make_job, clock, uploads, monkeypatch):
    cfg = make_cfg()
    path = make_job(cfg, status="failed", next_try=clock.now + 999)
    stale = twrec.jobs.list_jobs(cfg)
    assert twrec.upload.process_job(cfg, path, no_progress, retry=True)  # the watcher, after we listed the jobs
    assert not path.exists()

    monkeypatch.setattr(twrec.cli, "list_jobs", lambda cfg: stale)
    monkeypatch.setattr(twrec.cli, "housekeeping", lambda *a, **k: None)
    twrec.cli.cmd_upload(SimpleNamespace(config=str(cfg.path), retry=True, target=None))
    assert not path.exists()
    assert len(uploads.names) == 1


def test_upload_retry_leaves_a_job_locked_by_another_process_alone(
        make_cfg, make_job, clock, uploads, monkeypatch):
    cfg = make_cfg()
    path = make_job(cfg, status="failed", next_try=clock.now + 999)
    before = path.read_bytes()
    monkeypatch.setattr(twrec.cli, "housekeeping", lambda *a, **k: None)
    lock = twrec.util.try_lock(twrec.jobs.lock_path(path))
    try:
        twrec.cli.cmd_upload(SimpleNamespace(config=str(cfg.path), retry=True, target=None))
    finally:
        twrec.util.unlock(lock)
    assert path.read_bytes() == before
    assert uploads.names == []


# ───────────── files that are already on IA ─────────────

NAME = "foo-2026-01-02.ts"
ALT_NAME = f"foo-2026-01-02_{MD5[:8]}.ts"


@pytest.mark.parametrize("other", ["0" * 32, ""])  # "": IA lists it, but without an MD5
def test_a_different_file_on_ia_is_never_overwritten(
        make_cfg, make_job, clock, uploads, monkeypatch, other):
    cfg = make_cfg(ia="keep_hours = 0")
    path = make_job(cfg)
    uploads.files = {NAME: other}
    uploads.error = "boom"
    assert twrec.upload.process_job(cfg, path, no_progress)
    uploads.error = None
    assert twrec.upload.process_job(cfg, path, no_progress, retry=True)
    assert uploads.names == [ALT_NAME] * 2  # a retry uses the same name

    ((key, entry),) = twrec.jobs._verify_queue(cfg).items()
    assert (Path(key).name, entry["targets"]["ia"]["file"]) == (NAME, ALT_NAME)  # the local file is not renamed
    (record,) = twrec.util.read_jsonl(cfg.base / "uploaded.jsonl")
    assert (record["file"], record["uploaded_as"]) == (NAME, ALT_NAME)

    # What gets verified is the uploaded file, not the one that was there before
    checked = []
    monkeypatch.setattr(twrec.ia, "ia_remote_md5", lambda ident, name: checked.append(name) or MD5)
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert checked == [ALT_NAME]
    assert not Path(key).exists()


def test_nothing_is_uploaded_if_both_names_are_taken(make_cfg, make_job, clock, uploads):
    cfg = make_cfg()
    path = make_job(cfg)
    uploads.files = {NAME: "0" * 32, ALT_NAME: "1" * 32}
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert uploads.names == []
    assert ia_state(path)["status"] == "failed" and (path.parent / NAME).exists()


def test_upload_waits_until_ia_can_be_checked(make_cfg, make_job, clock, uploads):
    cfg = make_cfg()
    path = make_job(cfg)
    uploads.files = None
    assert twrec.upload.process_job(cfg, path, no_progress)
    state = ia_state(path)
    assert uploads.names == []
    assert (state["status"], state["next_try"]) == ("failed", clock.now + 300)
    assert (path.parent / NAME).exists()

    uploads.files = {}
    assert twrec.upload.process_job(cfg, path, no_progress, retry=True)
    assert uploads.names == [NAME]


@pytest.mark.parametrize("files", [{NAME: MD5}, {NAME: "0" * 32, ALT_NAME: MD5}])
def test_file_that_is_already_on_ia_is_not_uploaded_again(make_cfg, make_job, clock, uploads, files):
    cfg = make_cfg()
    path = make_job(cfg)
    uploads.files = files
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert uploads.names == [] and not path.exists()
    ((key, entry),) = twrec.jobs._verify_queue(cfg).items()
    assert files[entry["targets"]["ia"]["file"]] == MD5
    assert Path(key).exists() and not entry["targets"]["ia"].get("verified")  # still verified and kept as usual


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
            assert headers["x-archive-keep-old-version"] == "1"
            assert url.endswith("/item/b.ts")  # the given name, not the local one
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(requests, "put", fake_put)
        twrec.ia.ia_upload(cfg, "item", media, {"title": "t"}, no_progress, MD5, "b.ts")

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
        assert twrec.upload.process_job(cfg, path, no_progress)
        (key, entry), = twrec.jobs._verify_queue(cfg).items()
        assert entry["md5"] == MD5
        return cfg, path, Path(key)

    return run


def test_local_copy_is_deleted_only_once_verified_and_old_enough(uploaded, clock, remote):
    cfg, path, media = uploaded()
    twrec.upload.maybe_verify(cfg)
    assert remote.calls == 0  # first check is not due yet

    clock.now += twrec.ia.VERIFY_FIRST
    twrec.upload.maybe_verify(cfg)
    assert remote.calls == 1 and media.exists()
    assert twrec.jobs._verify_queue(cfg)[str(media)]["targets"]["ia"]["verified"]

    clock.now += 3600
    twrec.upload.maybe_verify(cfg)
    assert remote.calls == 1 and not media.exists()
    assert twrec.jobs._verify_queue(cfg) == {}


@pytest.mark.parametrize("answer", ["", None])
def test_unverified_copy_is_never_deleted(uploaded, clock, remote, answer):
    cfg, path, media = uploaded("keep_hours = 0")
    remote.md5 = answer
    clock.now += 30 * 86400
    twrec.upload.maybe_verify(cfg)
    twrec.upload.maybe_verify(cfg)
    assert remote.calls == 1  # the next check waits for VERIFY_RETRY
    clock.now += twrec.ia.VERIFY_RETRY
    twrec.upload.maybe_verify(cfg)
    assert remote.calls == 2
    assert media.exists() and str(media) in twrec.jobs._verify_queue(cfg)


def test_md5_mismatch_keeps_the_file_and_uploads_it_again(uploaded, clock, remote, uploads):
    cfg, path, media = uploaded("keep_hours = 0")
    remote.md5 = "0" * 32
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert media.exists()
    assert twrec.jobs._verify_queue(cfg) == {}
    job = load(path)
    assert (job["status"], job["file"]) == ("ready", media.name)
    assert job["targets"]["ia"]["status"] == "pending" and job["targets"]["ia"]["replace"]

    uploads.files = {media.name: "0" * 32}
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert uploads.names == [media.name] * 2  # same name, so it replaces the bad copy on IA
    (entry,) = twrec.jobs._verify_queue(cfg).values()
    assert "replace" not in entry["targets"]["ia"]  # that was only for this upload


def test_md5_mismatch_does_not_replace_a_file_that_changed_since(uploaded, clock, remote, uploads):
    cfg, path, media = uploaded("keep_hours = 0")
    remote.md5 = "0" * 32
    twrec.upload.maybe_verify(cfg, check_now=True)
    uploads.files = {media.name: "1" * 32}
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert uploads.names == [media.name, ALT_NAME]


def test_bad_copy_under_the_alternative_name_is_replaced(make_cfg, make_job, clock, remote, uploads):
    cfg = make_cfg()
    path = make_job(cfg)
    uploads.files = {NAME: "1" * 32}
    assert twrec.upload.process_job(cfg, path, no_progress)
    remote.md5 = "0" * 32
    twrec.upload.maybe_verify(cfg, check_now=True)
    uploads.files[ALT_NAME] = "0" * 32
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert uploads.names == [ALT_NAME] * 2


def test_verified_copy_is_kept_when_deletion_is_off(uploaded, clock, remote):
    cfg, path, media = uploaded("keep_hours = 0\ndelete_after_upload = false")
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert media.exists()
    assert twrec.jobs._verify_queue(cfg) == {}


@pytest.mark.parametrize("new", [b"new" * 50_000, b"n" * len(MEDIA)])  # the latter has the same size
@pytest.mark.parametrize("verified_before", [False, True])
def test_another_file_at_the_path_of_an_uploaded_one_is_not_deleted(
        uploaded, clock, remote, new, verified_before):
    cfg, path, media = uploaded()
    if verified_before:
        twrec.upload.maybe_verify(cfg, check_now=True)
    media.unlink()
    media.write_bytes(new)
    clock.now += 3600
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert media.read_bytes() == new
    assert twrec.jobs._verify_queue(cfg) == {}


@pytest.mark.parametrize("has_md5_of", [True, False])
def test_uploaded_copy_with_a_different_mtime_is_still_deleted(uploaded, clock, remote, has_md5_of):
    cfg, path, media = uploaded("keep_hours = 0")
    if not has_md5_of:
        twrec.jobs._verify_queue(cfg, lambda q: q[str(media)]["job"].pop("md5_of"))
    os.utime(media, (1, 1))
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert not media.exists()
    assert twrec.jobs._verify_queue(cfg) == {}


def test_uploaded_copy_removed_by_hand_is_dropped_from_the_queue(uploaded, clock, remote):
    cfg, path, media = uploaded("keep_hours = 0")
    media.unlink()
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert twrec.jobs._verify_queue(cfg) == {}


def test_md5_mismatch_does_not_upload_another_file_at_the_same_path(uploaded, clock, remote):
    cfg, path, media = uploaded()
    media.unlink()
    media.write_bytes(b"new")
    remote.md5 = "0" * 32
    twrec.upload.maybe_verify(cfg, check_now=True)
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
    twrec.upload.maybe_verify(cfg, check_now=True)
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


@pytest.mark.parametrize("body, expected", [
    ({"result": [{"name": "a.ts", "md5": "ABC"}, {"name": "item_files.xml"}]}, {"a.ts": "abc", "item_files.xml": ""}),
    ({"error": "Couldn't locate item 'item'"}, {}),  # IA's answer (with status 200) for an item that does not exist
    ({"error": "Internal error"}, None),
    ({}, None),
    ({"result": None}, None),
    ([], None),
])
def test_remote_file_list(monkeypatch, body, expected):
    r = SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)
    monkeypatch.setattr(requests, "get", lambda *a, **k: r)
    assert twrec.ia.ia_remote_files("item") == expected


# ───────────── derive ─────────────


@pytest.mark.parametrize("status, derived", [("ready", False), ("failed", False), ("attention", True)])
def test_derive_waits_for_every_file_except_those_that_need_attention(
        make_cfg, make_job, clock, monkeypatch, status, derived):
    cfg = make_cfg()
    make_job(cfg, status=status, identifier="item")
    twrec.ia.queue_derive(cfg, "item")
    clock.now += cfg.ia_derive_delay
    posts = []

    def post(url, json, **kwargs):
        posts.append(json["identifier"])
        return SimpleNamespace(content=b"x", json=lambda: {"success": True})

    monkeypatch.setattr(requests, "post", post)
    twrec.ia.maybe_derive(cfg)
    assert posts == (["item"] if derived else [])
    assert ("item" in twrec.jobs._derive_queue(cfg)) == (not derived)


# ───────────── MD5 progress, caching & rate tracker ─────────────


def test_file_md5_reports_progress_and_logs(tmp_path, monkeypatch, caplog):
    media = tmp_path / "big.mp4"
    media.write_bytes(MEDIA)
    monkeypatch.setattr(twrec.ia, "HASH_CHUNK", 30_000)
    seen = []
    with caplog.at_level("INFO", logger="twrec"):
        digest = twrec.ia.file_md5(media, progress=lambda done, total: seen.append((done, total)))
    assert digest == MD5
    assert seen == [(0, 100_000), (30_000, 100_000), (60_000, 100_000), (90_000, 100_000), (100_000, 100_000)]
    assert any("Hashing big.mp4" in rec.message for rec in caplog.records)


def test_md5_is_persisted_before_upload_and_not_recomputed_on_retry(make_cfg, make_job, clock, uploads, monkeypatch):
    cfg = make_cfg()
    path = make_job(cfg)
    real_md5 = twrec.ia.file_md5
    calls = []
    monkeypatch.setattr(twrec.upload, "file_md5", lambda p, progress=None: calls.append(p.name) or real_md5(p, progress))
    uploads.error = "boom"
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert len(calls) == 1
    job = load(path)
    assert job["md5"] == MD5 and job["status"] == "ready"
    media = path.parent / job["file"]
    st = media.stat()
    assert job["md5_of"] == [media.name, st.st_size, st.st_mtime_ns]

    uploads.error = None
    assert twrec.upload.process_job(cfg, path, no_progress, retry=True)
    assert len(calls) == 1 and not path.exists()


def test_md5_is_persisted_when_stopped_between_hash_and_upload(make_cfg, make_job, uploads, monkeypatch):
    cfg = make_cfg()
    path = make_job(cfg)
    real_md5 = twrec.ia.file_md5
    calls = []

    def hash_then_stop(p, progress=None):
        calls.append(p.name)
        digest = real_md5(p, progress)
        twrec.util.STOP.set()
        return digest

    monkeypatch.setattr(twrec.upload, "file_md5", hash_then_stop)
    with pytest.raises(twrec.util.Stopped):
        twrec.upload.process_job(cfg, path, no_progress)
    job = load(path)
    assert job["status"] == "ready" and job["md5"] == MD5 and "md5_of" in job
    assert uploads.names == []

    twrec.util.STOP.clear()
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert len(calls) == 1 and uploads.names == [NAME] and not path.exists()


def test_cmd_upload_shows_hashing_progress(make_cfg, make_job, uploads, monkeypatch, capsys):
    cfg = make_cfg()
    make_job(cfg)
    monkeypatch.setattr(twrec.ia, "HASH_CHUNK", 30_000)
    monkeypatch.setattr(twrec.cli, "housekeeping", lambda *a, **k: None)
    twrec.cli.cmd_upload(SimpleNamespace(config=str(cfg.path), retry=False, no_ia=False, no_youtube=False))
    out = capsys.readouterr().out
    assert "Preparing (MD5): foo-2026-01-02.ts" in out
    assert "100.0%" in out
    assert "foo-2026-01-02.ts → IA" in out


def test_rate_tracker():
    rt = twrec.util.RateTracker(window=10.0, step=0.5)
    assert rt.update(0, now=100.0) is None
    assert rt.update(1000, now=100.2) == pytest.approx(5000.0)
    assert rt.update(3000, now=101.0) == pytest.approx(3000.0)
    # Sliding window drops old samples beyond 10s
    assert rt.update(13000, now=111.0) == pytest.approx(1000.0)
    # Backward byte count resets the window
    assert rt.update(0, now=112.0) is None
    assert rt.update(2000, now=114.0) == pytest.approx(1000.0)
