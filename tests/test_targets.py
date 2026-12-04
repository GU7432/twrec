"""Several upload targets (IA and YouTube): per-target state, per-channel switches, verification and
deletion once every target has a file, and the YouTube upload protocol itself."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

import twrec.cli
import twrec.ia
import twrec.jobs
import twrec.upload
import twrec.util
import twrec.web
import twrec.youtube
from conftest import MEDIA, load

MD5 = hashlib.md5(MEDIA).hexdigest()
BOTH = '[youtube]\nenabled = true\nclient_id = "cid"\nclient_secret = "cs"\n'


def no_progress(sent, total):
    pass


@pytest.fixture
def both(make_cfg):
    """A config with IA and YouTube on, and YouTube authorized."""
    def make(extra=""):
        cfg = make_cfg(ia=f"keep_hours = 0\n{BOTH}{extra}")
        cfg.yt_token_file.write_text(json.dumps({"refresh_token": "rt", "client_id": "cid"}))
        return cfg

    return make


@pytest.fixture
def fake(monkeypatch):
    """Fake uploads to both targets. .fail[target] makes that one fail (an exception to raise);
    .ia_md5 / .yt_status is what each reports when verifying."""
    f = SimpleNamespace(calls=[], fail={}, ia_md5=MD5, yt_status="processed")

    def ia_upload(cfg, identifier, media, meta, progress, md5, name):
        f.calls.append("ia")
        if "ia" in f.fail:
            raise f.fail["ia"]

    def yt_upload(cfg, job, state, media, progress, save):
        f.calls.append("youtube")
        if "youtube" in f.fail:
            raise f.fail["youtube"]
        return {"video_id": "vid1"}

    def yt_verify(cfg, info):
        return {"processed": "ok", "uploaded": "pending"}.get(f.yt_status, ("problem", f.yt_status))

    monkeypatch.setattr(twrec.ia, "ia_upload", ia_upload)
    monkeypatch.setattr(twrec.ia, "ia_remote_files", lambda identifier: {})
    monkeypatch.setattr(twrec.ia, "ia_remote_md5", lambda identifier, name: f.ia_md5)
    monkeypatch.setattr(twrec.youtube, "upload", yt_upload)
    monkeypatch.setattr(twrec.youtube, "verify", yt_verify)
    return f


def media_of(cfg) -> Path:
    return cfg.output_dir / "foo" / "foo-2026-01-02.ts"


def test_a_job_is_uploaded_to_every_target_then_deleted_once_both_verified(both, make_job, clock, fake):
    cfg = both()
    path = make_job(cfg)
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert fake.calls == ["ia", "youtube"] and not path.exists()
    (key, entry), = twrec.jobs._verify_queue(cfg).items()
    assert set(entry["targets"]) == {"ia", "youtube"}
    assert entry["targets"]["youtube"]["video_id"] == "vid1"
    records = twrec.util.read_jsonl(cfg.base / "uploaded.jsonl")
    assert [r["target"] for r in records] == ["ia", "youtube"] and records[1]["video_id"] == "vid1"

    fake.yt_status = "uploaded"  # still processing: IA alone is not enough to delete it
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert media_of(cfg).exists()
    assert twrec.jobs.local_files(cfg)[0]["status"] == "uploaded, verifying"

    fake.yt_status = "processed"
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert not media_of(cfg).exists() and twrec.jobs._verify_queue(cfg) == {}


def test_one_failing_target_does_not_hold_up_the_other(both, make_job, clock, fake):
    cfg = both()
    path = make_job(cfg)
    fake.fail["youtube"] = twrec.util.UploadError("quota", retry_at=clock.now + 9999)
    assert twrec.upload.process_job(cfg, path, no_progress)
    job = load(path)
    assert job["targets"]["ia"]["status"] == "done"
    assert job["targets"]["youtube"]["status"] == "failed"
    assert job["targets"]["youtube"]["next_try"] == clock.now + 9999  # the target's own time, not the backoff
    (entry,) = twrec.jobs.local_files(cfg)
    assert entry["status"] == "failed"
    assert twrec.jobs.describe_targets(entry["targets"]) == "IA uploaded · YouTube failed"

    # IA is verified meanwhile, but the file is kept for YouTube
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert media_of(cfg).exists()

    # IA's item is not held up by the YouTube upload: it can be derived
    assert not twrec.upload.process_job(cfg, path, no_progress)  # not due yet
    del fake.fail["youtube"]
    clock.now += 9999
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert fake.calls == ["ia", "youtube", "youtube"] and not path.exists()
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert not media_of(cfg).exists()


def test_derive_does_not_wait_for_other_targets(both, make_job, clock, fake, monkeypatch):
    cfg = both()
    path = make_job(cfg)
    fake.fail["youtube"] = RuntimeError("down")
    twrec.upload.process_job(cfg, path, no_progress)
    clock.now += cfg.ia_derive_delay
    posts = []
    monkeypatch.setattr(requests, "post", lambda url, json, **k: posts.append(json["identifier"]) or
                        SimpleNamespace(content=b"x", json=lambda: {"success": True}))
    twrec.ia.maybe_derive(cfg)
    assert posts == ["foo-2026-01-02"]


def test_a_target_that_is_not_set_up_yet_keeps_the_file(both, make_job, clock, fake):
    cfg = both()
    cfg.yt_token_file.unlink()  # not authorized
    path = make_job(cfg)
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert fake.calls == ["ia"] and path.exists()
    assert twrec.jobs.local_files(cfg)[0]["status"] == "queued"
    assert not twrec.upload.process_job(cfg, path, no_progress)  # nothing to do until it is authorized

    cfg.yt_token_file.write_text(json.dumps({"refresh_token": "rt", "client_id": "cid"}))
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert fake.calls == ["ia", "youtube"] and not path.exists()


def test_turning_a_target_off_for_a_channel_finishes_its_jobs(both, make_job, clock, fake):
    cfg = both()
    cfg.channels_file.write_text("foo\n")
    path = make_job(cfg)
    fake.fail["youtube"] = RuntimeError("down")
    twrec.upload.process_job(cfg, path, no_progress)
    assert path.exists()
    twrec.config.set_channel_upload(cfg.channels_file, {"foo"}, False, "youtube")
    assert twrec.upload.process_job(cfg, path, no_progress, retry=True)
    assert fake.calls == ["ia", "youtube"] and not path.exists()


def test_a_channel_with_one_target_off_only_goes_to_the_other(both, make_job, clock, fake):
    cfg = both()
    cfg.channels_file.write_text("foo no-ia\n")
    path = make_job(cfg)
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert fake.calls == ["youtube"] and not path.exists()


def test_upload_command_can_be_limited_to_one_target(both, make_job, clock, fake, monkeypatch):
    cfg = both()
    path = make_job(cfg)
    monkeypatch.setattr(twrec.cli, "housekeeping", lambda *a, **k: None)
    twrec.cli.cmd_upload(SimpleNamespace(config=str(cfg.path), retry=False, no_ia=True, no_youtube=False))
    assert fake.calls == ["youtube"]
    assert load(path)["targets"]["youtube"]["status"] == "done"


def test_a_problem_on_youtube_keeps_the_file_and_is_shown(both, make_job, clock, fake, capsys):
    cfg = both()
    path = make_job(cfg)
    twrec.upload.process_job(cfg, path, no_progress)
    fake.yt_status = "rejected"
    twrec.upload.maybe_verify(cfg, check_now=True)
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert media_of(cfg).exists()
    (entry,) = twrec.jobs.local_files(cfg)
    assert entry["status"] == "uploaded, problem"
    (f,) = twrec.web.web_files(cfg)["files"]
    assert [t.get("problem") for t in f["targets"]] == [None, "rejected"]
    assert f["targets"][1]["link"] == "https://youtu.be/vid1"
    capsys.readouterr()
    twrec.cli.cmd_status(SimpleNamespace(config=str(cfg.path)))
    assert "! foo-2026-01-02.ts  uploaded, problem  [IA ✓ · YouTube ✗ rejected]" in capsys.readouterr().out


def test_ia_mismatch_while_youtube_is_pending_requeues_ia_in_the_same_job(both, make_job, clock, fake):
    cfg = both()
    path = make_job(cfg)
    fake.fail["youtube"] = RuntimeError("down")
    twrec.upload.process_job(cfg, path, no_progress)
    fake.ia_md5 = "0" * 32
    twrec.upload.maybe_verify(cfg, check_now=True)
    job = load(path)
    assert job["targets"]["ia"]["status"] == "pending"
    assert job["targets"]["ia"]["replace"] == ["foo-2026-01-02.ts", "0" * 32]
    assert job["targets"]["youtube"]["status"] == "failed"


def test_ia_mismatch_after_both_requeues_only_ia(both, make_job, clock, fake):
    cfg = both()
    path = make_job(cfg)
    twrec.upload.process_job(cfg, path, no_progress)
    fake.ia_md5 = "0" * 32
    twrec.upload.maybe_verify(cfg, check_now=True)
    job = load(path)
    assert job["targets"]["ia"]["status"] == "pending"
    assert job["targets"]["youtube"] == {"status": "done", "video_id": "vid1", "uploaded": clock.now}
    fake.ia_md5 = MD5
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert fake.calls == ["ia", "youtube", "ia"] and not path.exists()
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert not media_of(cfg).exists()


def test_page_and_status_show_each_target(both, make_job, clock, fake, capsys):
    cfg = both()
    cfg.channels_file.write_text("foo\nbar no-youtube\n")
    path = make_job(cfg)
    fake.fail["youtube"] = RuntimeError("down")
    twrec.upload.process_job(cfg, path, no_progress)
    cfg.history_file.write_text(json.dumps({"login": "foo", "identifier": "foo-2026-01-02",
                                            "file": "foo-2026-01-02.ts"}) + "\n")
    page = twrec.web.web_snapshot(cfg)
    assert [c["off"] for c in page["channels"]] == [[], ["youtube"]]
    cfg.channels_file.write_text("foo\nbar no-upload no-youtube\n")
    assert [c["off"] for c in twrec.web.web_snapshot(cfg)["channels"]] == [[], ["upload", "youtube"]]
    (q,) = page["queue"]
    assert q["view"] == "failed"
    assert [(t["label"], t["status"]) for t in q["targets"]] == [("IA", "done"), ("YouTube", "failed")]
    assert q["targets"][0]["link"] == "https://archive.org/details/foo-2026-01-02"
    assert page["history"][0]["upload"] == "failed"
    assert [t["target"] for t in page["history"][0]["targets"]] == ["ia", "youtube"]

    capsys.readouterr()
    twrec.cli.cmd_status(SimpleNamespace(config=str(cfg.path)))
    out = capsys.readouterr().out
    assert "bar (upload off, YouTube off)" in out
    assert "config.toml: upload on · IA on · YouTube on" in out
    assert "✗ foo-2026-01-02.ts  YouTube failed 1 time(s), retrying in 5 min: down" in out


# ───────────── older versions ─────────────


def test_jobs_and_verify_entries_of_older_versions_still_work(make_cfg, make_job, clock, fake):
    cfg = make_cfg(ia="keep_hours = 0")
    path = make_job(cfg, status="failed", attempts=3, error="boom", next_try=clock.now + 99)
    (entry,) = twrec.jobs.local_files(cfg)
    assert entry["status"] == "failed" and entry["targets"][0]["attempts"] == 3
    twrec.upload.process_job(cfg, path, no_progress)  # only finalizes it
    assert fake.calls == [] and load(path)["targets"]["ia"]["attempts"] == 3
    clock.now += 99
    assert twrec.upload.process_job(cfg, path, no_progress) and not path.exists()

    # A verify.json entry as an older version wrote it
    media = media_of(cfg)
    twrec.util.write_json(cfg.verify_file, {str(media): {
        "identifier": "foo-2026-01-02", "file": media.name, "md5": MD5, "uploaded": clock.now,
        "next_check": clock.now, "job_path": str(path), "job": {"login": "foo", "md5": MD5}}})
    assert twrec.jobs.local_files(cfg)[0]["status"] == "uploaded, verifying"
    twrec.upload.maybe_verify(cfg)
    assert not media.exists()


# ───────────── YouTube itself ─────────────


class FakeYouTube:
    """Just enough of Google's token endpoint and the YouTube resumable upload protocol."""

    def __init__(self, size):
        self.size, self.got, self.sessions, self.inserts = size, 0, 0, 0
        self.cut = []  # chunk numbers whose connection drops half-way
        self.chunks = 0
        self.error = None  # (status, reason) for the next request that starts a session
        self.done = False

    def post(self, url, data=None, timeout=None):
        assert url == twrec.youtube.TOKEN_URL and data["refresh_token"] == "rt"
        return resp(200, {"access_token": "at", "expires_in": 3600})

    def request(self, method, url, headers=None, data=None, params=None, timeout=None):
        assert headers["Authorization"] == "Bearer at"
        if method == "POST":
            if self.error:
                status, reason = self.error
                return resp(status, {"error": {"errors": [{"reason": reason}], "message": reason}})
            body = json.loads(data)
            assert len(body["snippet"]["title"]) <= 100
            self.sessions += 1
            self.got, self.done = 0, False
            return resp(200, headers={"Location": f"https://upload/s{self.sessions}"})
        assert method == "PUT" and url == f"https://upload/s{self.sessions}"
        rng = headers["Content-Range"]
        if rng.startswith("bytes */"):
            return self.state()
        start = int(rng.split()[1].split("-")[0])
        assert start == self.got
        self.chunks += 1
        if self.chunks in self.cut:
            data.read(len(data) // 2)
            raise requests.ConnectionError("reset")
        while chunk := data.read(1 << 20):
            self.got += len(chunk)
        return self.state()

    def state(self):
        if self.got >= self.size:
            if not self.done:
                self.done = True
                self.inserts += 1
            return resp(201, {"id": f"v{self.sessions}"})
        return resp(308, headers={"Range": f"bytes=0-{self.got - 1}"} if self.got else {})


def resp(status, body=None, headers=None):
    return SimpleNamespace(status_code=status, headers=headers or {}, json=lambda: body or {},
                           text=json.dumps(body or {}))


@pytest.fixture
def yt(both, make_job, clock, monkeypatch):
    twrec.youtube._tokens.clear()
    cfg = both()
    cfg.channels_file.write_text("foo no-ia\n")
    path = make_job(cfg)
    f = FakeYouTube(len(MEDIA))
    monkeypatch.setattr(twrec.youtube, "CHUNK", 30_000)
    monkeypatch.setattr(requests, "post", f.post)
    monkeypatch.setattr(requests, "request", f.request)
    f.cfg, f.path = cfg, path
    return f


def test_youtube_upload_in_chunks(yt):
    assert twrec.upload.process_job(yt.cfg, yt.path, no_progress)
    assert (yt.chunks, yt.inserts, yt.sessions) == (4, 1, 1)
    (entry,) = twrec.jobs._verify_queue(yt.cfg).values()
    assert entry["targets"]["youtube"]["video_id"] == "v1"


def test_youtube_upload_resumes_after_a_dropped_connection(yt, clock):
    yt.cut = [2]
    assert twrec.upload.process_job(yt.cfg, yt.path, no_progress)
    assert (yt.sessions, yt.inserts) == (1, 1) and not yt.path.exists()
    assert clock.sleeps == [30]


def test_youtube_upload_resumes_its_session_after_a_restart(yt, clock, monkeypatch):
    yt.cut = [2, 3, 4, 5, 6, 7]  # gives up for now
    assert twrec.upload.process_job(yt.cfg, yt.path, no_progress)
    state = load(yt.path)["targets"]["youtube"]
    assert state["status"] == "failed" and state["session"]["url"] == "https://upload/s1"
    yt.cut = []
    assert twrec.upload.process_job(yt.cfg, yt.path, no_progress, retry=True)
    assert (yt.sessions, yt.inserts) == (1, 1)  # carried on with the same session: one video


def test_youtube_upload_that_had_finished_is_not_made_twice(yt, monkeypatch):
    # twrec was stopped right after the last chunk, before it could record that
    def crash(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(twrec.youtube, "finished", crash)
    with pytest.raises(KeyboardInterrupt):
        twrec.upload.process_job(yt.cfg, yt.path, no_progress)
    monkeypatch.undo()
    monkeypatch.setattr(requests, "post", yt.post)
    monkeypatch.setattr(requests, "request", yt.request)
    assert twrec.upload.process_job(yt.cfg, yt.path, no_progress)
    assert (yt.sessions, yt.inserts) == (1, 1) and not yt.path.exists()


def test_youtube_quota_waits_until_it_resets(yt, clock):
    yt.error = (403, "quotaExceeded")
    assert twrec.upload.process_job(yt.cfg, yt.path, no_progress)
    state = load(yt.path)["targets"]["youtube"]
    assert state["status"] == "failed" and "quotaExceeded" in state["error"]
    assert state["next_try"] == twrec.youtube.quota_reset(clock.now)
    assert yt.sessions == 0


def test_quota_reset_is_midnight_pacific():
    # 2026-07-01 12:00 UTC = 05:00 PDT; resets at 2026-07-02 00:00 PDT = 07:00 UTC
    from datetime import datetime, timezone
    now = datetime(2026, 7, 1, 12, tzinfo=timezone.utc).timestamp()
    assert twrec.youtube.quota_reset(now) == datetime(2026, 7, 2, 7, tzinfo=timezone.utc).timestamp() + 300


def test_expired_authorization_says_what_to_do(yt, monkeypatch):
    monkeypatch.setattr(requests, "post", lambda *a, **k: resp(400, {"error": "invalid_grant"}))
    assert twrec.upload.process_job(yt.cfg, yt.path, no_progress)
    assert "twrec auth youtube" in load(yt.path)["targets"]["youtube"]["error"]


def test_video_metadata_stays_within_youtube_limits(both):
    cfg = both('title = "{name} <{title}>{part_suffix}"\ntags = ["{title}", "a,b", "a b"]')
    job = {"login": "foo", "name": "Foo", "date": "2026-01-02", "stream_title": "x" * 200, "part": 2,
           "parted": True, "recorded_at": "2026-01-02T20:00:00+08:00"}
    body = twrec.youtube.video_body(cfg, job)
    assert body["snippet"]["title"] == "Foo " + "x" * 96
    assert "<" not in body["snippet"]["title"]
    assert body["snippet"]["tags"] == ["x" * 200, "a b"]  # "a,b" becomes "a b", which is a duplicate
    assert body["status"] == {"privacyStatus": "private", "selfDeclaredMadeForKids": False}
    assert body["recordingDetails"] == {"recordingDate": "2026-01-02T12:00:00Z"}
    job["parted"] = False
    job["stream_title"] = "hi"
    assert twrec.youtube.video_body(cfg, job)["snippet"]["title"] == "Foo hi"


@pytest.mark.parametrize("status, expected", [
    ("processed", "ok"), ("uploaded", "pending"), ("rejected", ("problem", "YouTube: rejected (duplicate)")),
])
def test_youtube_verify(both, monkeypatch, status, expected):
    twrec.youtube._tokens.clear()
    cfg = both()
    monkeypatch.setattr(requests, "post", lambda *a, **k: resp(200, {"access_token": "at"}))
    monkeypatch.setattr(requests, "request", lambda *a, **k: resp(200, {"items": [{"id": "v", "status": {
        "uploadStatus": status, "rejectionReason": "duplicate"}}]}))
    assert twrec.youtube.verify(cfg, {"video_id": "v"}) == expected


def test_bad_youtube_template_is_rejected(make_cfg):
    with pytest.raises(SystemExit, match=r"\[youtube\] title"):
        make_cfg(ia='[youtube]\ntitle = "{nope}"')


def test_auth_youtube_saves_a_private_token(make_cfg, monkeypatch, capsys):
    import threading
    import urllib.request
    from urllib.parse import parse_qs, urlparse

    twrec.youtube._tokens.clear()
    cfg = make_cfg(ia=BOTH)
    printed = []
    monkeypatch.setattr(twrec.youtube, "print", lambda *a, **k: printed.append(" ".join(map(str, a))),
                        raising=False)
    posts = []

    def post(url, data=None, timeout=None):
        posts.append(data)
        return resp(200, {"access_token": "at", "refresh_token": "rt", "expires_in": 3600,
                          "scope": " ".join(twrec.youtube.SCOPES)})

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", lambda *a, **k: resp(200, {"items": [
        {"id": "UC1", "snippet": {"title": "My channel"}}]}))
    t = threading.Thread(target=twrec.youtube.authorize, args=(cfg,))
    t.start()
    while not printed or not any(p.startswith("https://") for p in printed):
        t.join(0.05)
    url = next(p for p in printed if p.startswith("https://"))
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert q["code_challenge_method"] == "S256" and q["access_type"] == "offline"
    urllib.request.urlopen(f"{q['redirect_uri']}/?code=abc&state={q['state']}", timeout=5).read()
    t.join(5)
    assert not t.is_alive()
    assert posts[0]["code"] == "abc" and posts[0]["code_verifier"]
    tok = json.loads(cfg.yt_token_file.read_text())
    assert (tok["refresh_token"], tok["channel_title"]) == ("rt", "My channel")
    assert cfg.yt_token_file.stat().st_mode & 0o777 == 0o600
    assert twrec.upload.target_problem(cfg, "youtube") is None


def test_master_switch_in_the_config_keeps_every_file(make_cfg, make_job, clock, fake):
    cfg = make_cfg(top="remux_mp4 = false\nupload = false", ia=BOTH)
    path = make_job(cfg)
    twrec.upload.process_job(cfg, path, no_progress)  # only finalizes it
    assert fake.calls == [] and path.exists()
    assert twrec.jobs.local_files(cfg)[0]["status"] == "held"


def test_a_run_without_one_target_keeps_files_for_it(both, make_job, clock, fake, monkeypatch):
    import twrec.recorder
    cfg = both()
    path = make_job(cfg)
    watcher = twrec.recorder.Watcher(cfg, upload=True, skip=["youtube"])
    monkeypatch.setattr(watcher.stop_ev, "wait", lambda timeout: watcher.stop_ev.set())
    monkeypatch.setattr(twrec.recorder, "housekeeping", lambda *a, **k: None)
    watcher.worker()
    assert fake.calls == ["ia"] and path.exists()  # kept for YouTube, which only this run skips
    assert load(path)["targets"]["ia"]["status"] == "done"


# ───────────── skipping MD5 when IA is not due ─────────────


def test_youtube_only_skips_md5_and_still_verifies_and_deletes(both, make_job, clock, fake, monkeypatch):
    cfg = both()
    cfg.channels_file.write_text("foo no-ia\n")
    path = make_job(cfg)

    def fail_md5(*a, **k):
        raise AssertionError("file_md5 should not be called when IA is not due")

    monkeypatch.setattr(twrec.upload, "file_md5", fail_md5)
    monkeypatch.setattr(twrec.ia, "file_md5", fail_md5)
    assert twrec.upload.process_job(cfg, path, no_progress)
    assert fake.calls == ["youtube"] and not path.exists()

    (record,) = twrec.util.read_jsonl(cfg.base / "uploaded.jsonl")
    assert record["target"] == "youtube" and record["video_id"] == "vid1" and "md5" not in record

    media = media_of(cfg)
    st = media.stat()
    ((key, entry),) = twrec.jobs._verify_queue(cfg).items()
    assert key == str(media)
    assert "md5" not in entry and entry["file_of"] == [media.name, st.st_size, st.st_mtime_ns]

    twrec.upload.maybe_verify(cfg, check_now=True)
    assert not media.exists() and twrec.jobs._verify_queue(cfg) == {}


@pytest.mark.parametrize("how", ["different_size", "different_mtime"])
def test_youtube_only_does_not_delete_replaced_file_without_md5(both, make_job, clock, fake, monkeypatch, how):
    import os
    cfg = both()
    cfg.channels_file.write_text("foo no-ia\n")
    path = make_job(cfg)
    monkeypatch.setattr(twrec.upload, "file_md5", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no md5")))
    assert twrec.upload.process_job(cfg, path, no_progress)
    media = media_of(cfg)
    if how == "different_size":
        media.write_bytes(b"replaced" * 20_000)
    else:
        media.write_bytes(b"r" * len(MEDIA))
        os.utime(media, (1, 1))
    twrec.upload.maybe_verify(cfg, check_now=True)
    assert media.exists() and twrec.jobs._verify_queue(cfg) == {}


def test_youtube_first_then_ia_computes_md5_later(both, make_job, clock, fake, monkeypatch):
    cfg = both()
    path = make_job(cfg)
    real_md5 = twrec.ia.file_md5
    md5_calls = []
    monkeypatch.setattr(twrec.upload, "file_md5", lambda p, progress=None: md5_calls.append(p.name) or real_md5(p, progress))

    assert twrec.upload.process_job(cfg, path, no_progress, only=["youtube"])
    assert fake.calls == ["youtube"] and md5_calls == [] and path.exists()
    assert "md5" not in load(path)

    assert twrec.upload.process_job(cfg, path, no_progress, only=["ia"])
    assert fake.calls == ["youtube", "ia"] and len(md5_calls) == 1 and not path.exists()
    (entry,) = twrec.jobs._verify_queue(cfg).values()
    assert entry["md5"] == MD5 and set(entry["targets"]) == {"youtube", "ia"}

    twrec.upload.maybe_verify(cfg, check_now=True)
    assert not media_of(cfg).exists() and twrec.jobs._verify_queue(cfg) == {}
