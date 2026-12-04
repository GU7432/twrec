"""Finalizing (naming), remuxing (including recovery after an interruption at any point) and `twrec resolve`."""

import io
import os
import shutil
import signal
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

import twrec.cli
import twrec.ia
import twrec.jobs
import twrec.upload
import twrec.util
from conftest import MEDIA, load, media_names


class Crash(BaseException):
    """Like a killed process: not caught by `except Exception`."""


def crash_before(monkeypatch, n: int):
    """Crash instead of doing the n-th (0-based) file rename/replace/delete."""
    count = 0

    def wrap(real):
        def op(self, *args, **kwargs):
            nonlocal count
            count += 1
            if count > n:
                raise Crash
            return real(self, *args, **kwargs)
        return op

    for name in ("rename", "replace", "unlink"):
        monkeypatch.setattr(Path, name, wrap(getattr(Path, name)))


@pytest.fixture
def ffmpeg(monkeypatch):
    """Fake ffmpeg that copies its input (or only the first .keep bytes of it). Every byte counts
    as a packet."""
    state = SimpleNamespace(ok=True, code=1, calls=0, keep=None, probe_ok=True, stderr="", kwargs={})

    def run(cmd, **kwargs):
        state.calls += 1
        state.kwargs = kwargs
        if state.ok:
            Path(cmd[-1]).write_bytes(Path(cmd[cmd.index("-i") + 1]).read_bytes()[:state.keep])
        return SimpleNamespace(returncode=0 if state.ok else state.code, stderr=state.stderr)

    def count_packets(path):
        if not state.probe_ok:
            raise ValueError("ffprobe failed")
        return Counter(video=path.stat().st_size)

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(twrec.jobs, "run", run)
    monkeypatch.setattr(twrec.jobs, "count_packets", count_packets)
    monkeypatch.setattr(twrec.jobs, "check_audio_format", lambda src, packets: None)
    return state


# ───────────── naming ─────────────


def test_part_numbers_without_segmenting(make_cfg, make_job):
    cfg = make_cfg()
    for i in range(3):
        path = make_job(cfg, f"rec_{i}")
        twrec.jobs.finalize_job(cfg, path, load(path))
        assert load(path)["part"] == i + 1
    assert media_names(path.parent) == ["foo-2026-01-02-p2.ts", "foo-2026-01-02-p3.ts", "foo-2026-01-02.ts"]


def test_segmented_recordings_always_get_a_suffix(make_cfg, make_job):
    cfg = make_cfg('segment = "2h"')
    path = make_job(cfg)
    twrec.jobs.finalize_job(cfg, path, load(path))
    assert load(path)["file"] == "foo-2026-01-02-p1.ts"


def test_part_numbers_are_counted_per_item(make_cfg, make_job):
    cfg = make_cfg()
    for login in ("foo", "bar"):
        path = make_job(cfg, login=login)
        twrec.jobs.finalize_job(cfg, path, load(path))
        assert load(path)["part"] == 1


def test_templates_and_sanitizing(make_cfg, make_job):
    cfg = make_cfg(ia='identifier = "{login} {title}"\n'
                      + 'filename = "{title}"\ntitle = "{name}: {title}"\nsubject = ["x", "{login}"]\n'
                        'collection = "c"\n[ia.extra_metadata]\nlanguage = "{login}-lang"\ntags = ["{date}"]')
    path = make_job(cfg, stream_title="a/b 直播")
    twrec.jobs.finalize_job(cfg, path, load(path))
    job = load(path)
    assert job["identifier"] == "foo_a_b___"
    assert job["file"] == "a_b 直播.ts"
    assert job["metadata"] == {
        "mediatype": "movies", "title": "Foo: a/b 直播", "creator": "foo", "date": "2026-01-02",
        "subject": ["x", "foo"], "collection": "c", "language": "foo-lang", "tags": ["2026-01-02"]}


def test_reconnect_continues_the_previous_item(make_cfg, make_job):
    cfg = make_cfg()
    path = make_job(cfg, item="foo-2026-01-01")
    twrec.jobs.finalize_job(cfg, path, load(path))
    assert load(path)["identifier"] == "foo-2026-01-01"


def test_existing_file_is_never_overwritten(make_cfg, make_job):
    cfg = make_cfg()
    path = make_job(cfg)
    other = path.parent / "foo-2026-01-02.ts"
    other.write_bytes(b"other")
    twrec.jobs.finalize_job(cfg, path, load(path))
    assert other.read_bytes() == b"other"
    assert load(path)["file"] == "foo-2026-01-02_2.ts"
    assert (path.parent / "foo-2026-01-02_2.ts").read_bytes() == MEDIA


# ───────────── recovery ─────────────


@pytest.mark.parametrize("attr, bad", [
    ("ia_title", "{typo}"), ("ia_subject", ["{typo}"]), ("ia_filename", "{typo}"),
    ("ia_identifier", "{typo}"), ("ia_extra", {"x": "{typo}"}),
])
def test_bad_template_changes_nothing_and_recovers_once_fixed(make_cfg, make_job, attr, bad):
    cfg = make_cfg()
    setattr(cfg, attr, bad)  # Config itself rejects these, see test_config.py
    path = make_job(cfg)
    before = load(path)
    for _ in range(2):
        with pytest.raises(KeyError):
            twrec.jobs.prepare_job(cfg, path, load(path))
    assert load(path) == before
    assert media_names(path.parent) == ["rec_1.ts"]

    media = twrec.jobs.prepare_job(make_cfg(), path, load(path))
    assert media.name == "foo-2026-01-02.ts"  # the failed attempts used up no part numbers
    assert media.read_bytes() == MEDIA


# finalize: parts.json, job (pending), media rename, job
@pytest.mark.parametrize("n", range(4))
def test_finalize_survives_a_crash_at_any_point(make_cfg, make_job, n):
    cfg = make_cfg()
    path = make_job(cfg)
    with pytest.MonkeyPatch.context() as mp:
        crash_before(mp, n)
        with pytest.raises(Crash):
            twrec.jobs.finalize_job(cfg, path, load(path))

    # `twrec files` / `twrec delete` still see one recording that belongs to the job
    entries = twrec.jobs.local_files(cfg)
    assert [(e["job_path"], e["status"]) for e in entries] == [(path, "recording")]

    media = twrec.jobs.prepare_job(cfg, path, load(path))
    job = load(path)
    assert media.read_bytes() == MEDIA
    assert media_names(path.parent) == [media.name] == [job["file"]]
    assert job["status"] == "ready" and "pending" not in job
    # A crash right after parts.json is written (n == 1) skips a number, but never reuses one
    assert job["part"] == (2 if n == 1 else 1)


def test_resumed_finalize_does_not_overwrite_a_file_that_appeared_meanwhile(make_cfg, make_job):
    cfg = make_cfg()
    path = make_job(cfg)
    with pytest.MonkeyPatch.context() as mp:
        crash_before(mp, 2)  # planned, but not renamed yet
        with pytest.raises(Crash):
            twrec.jobs.finalize_job(cfg, path, load(path))
    other = path.parent / load(path)["pending"]["file"]
    other.write_bytes(b"other")

    media = twrec.jobs.prepare_job(cfg, path, load(path))
    assert other.read_bytes() == b"other"
    assert media != other and media.read_bytes() == MEDIA


@pytest.mark.parametrize("suffix", twrec.jobs.MEDIA_SUFFIXES)
def test_finalize_avoids_names_used_with_another_suffix(make_cfg, make_job, suffix):
    cfg = make_cfg()
    path = make_job(cfg)
    other = path.parent / f"foo-2026-01-02{suffix}"
    other.write_bytes(b"other")
    assert twrec.jobs.prepare_job(cfg, path, load(path)).name == "foo-2026-01-02_2.ts"
    assert other.read_bytes() == b"other"


@pytest.mark.parametrize("suffix", twrec.jobs.MEDIA_SUFFIXES)
def test_finalize_avoids_names_still_in_the_verify_queue(make_cfg, make_job, suffix):
    cfg = make_cfg()
    path = make_job(cfg)
    gone = path.parent / f"foo-2026-01-02{suffix}"
    twrec.jobs._verify_queue(cfg, lambda q: q.__setitem__(str(gone), {}))
    assert twrec.jobs.prepare_job(cfg, path, load(path)).name == "foo-2026-01-02_2.ts"


def test_remux_avoids_names_still_in_the_verify_queue(make_cfg, make_job, ffmpeg):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    twrec.jobs.finalize_job(cfg, path, load(path))
    gone = path.parent / "foo-2026-01-02.mp4"
    twrec.jobs._verify_queue(cfg, lambda q: q.__setitem__(str(gone), {}))
    assert twrec.jobs.remux_only(cfg, path)
    assert load(path)["file"] == "foo-2026-01-02_2.mp4"


def test_unreadable_verify_queue_does_not_block_finalizing(make_cfg, make_job):
    cfg = make_cfg()
    path = make_job(cfg)
    cfg.verify_file.write_text("{broken")
    assert twrec.jobs.prepare_job(cfg, path, load(path)).name == "foo-2026-01-02.ts"


def test_same_filename_in_different_items_keeps_both_recordings(make_cfg, make_job, ffmpeg):
    cfg = make_cfg("remux_mp4 = true", ia='filename = "{login}"')
    for i, date in enumerate(("2026-01-01", "2026-01-02")):
        path = make_job(cfg, f"rec_{i}", date=date)
        (path.parent / f"rec_{i}.ts").write_bytes(MEDIA + date.encode())
        assert twrec.jobs.remux_only(cfg, path)
        media = path.parent / load(path)["file"]
        assert media.read_bytes() == MEDIA + date.encode()
    assert media_names(path.parent) == ["foo.mp4", "foo_2.mp4"]
    assert (path.parent / "foo.mp4").read_bytes() == MEDIA + b"2026-01-01"


# As in test_remux_survives_a_crash_at_any_point, with another recording's mp4 already in the way
# (possible for a .ts that was finalized by an older version)
@pytest.mark.parametrize("n", [*range(6), None])
def test_remux_never_overwrites_another_mp4(make_cfg, make_job, ffmpeg, n):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    twrec.jobs.finalize_job(cfg, path, load(path))
    other = path.parent / "foo-2026-01-02.mp4"
    other.write_bytes(b"other")
    if n is not None:
        with pytest.MonkeyPatch.context() as mp:
            crash_before(mp, n)
            with pytest.raises(Crash):
                twrec.jobs.remux_only(cfg, path)
    assert twrec.jobs.remux_only(cfg, path)
    assert other.read_bytes() == b"other"
    job = load(path)
    assert job["file"] == "foo-2026-01-02_2.mp4"
    assert (path.parent / job["file"]).read_bytes() == MEDIA
    assert media_names(path.parent) == ["foo-2026-01-02.mp4", "foo-2026-01-02_2.mp4"]


def test_interrupted_remux_does_not_adopt_an_mp4_that_appeared_meanwhile(make_cfg, make_job, ffmpeg):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    twrec.jobs.finalize_job(cfg, path, load(path))
    with pytest.MonkeyPatch.context() as mp:
        crash_before(mp, 2)  # remux_to saved, but the mp4 is not in place yet
        with pytest.raises(Crash):
            twrec.jobs.remux_only(cfg, path)
    other = path.parent / load(path)["remux_to"]
    other.write_bytes(b"other")
    assert twrec.jobs.remux_only(cfg, path)
    assert other.read_bytes() == b"other"
    assert (path.parent / load(path)["file"]).read_bytes() == MEDIA


# remux: job (remuxing), job (remux_to), mp4, job (points at the mp4), delete .ts, job
@pytest.mark.parametrize("n", range(6))
def test_remux_survives_a_crash_at_any_point(make_cfg, make_job, ffmpeg, n):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    twrec.jobs.finalize_job(cfg, path, load(path))
    with pytest.MonkeyPatch.context() as mp:
        crash_before(mp, n)
        with pytest.raises(Crash):
            twrec.jobs.remux_only(cfg, path)
    job = load(path)
    assert (path.parent / job["file"]).read_bytes() == MEDIA  # the job never points at a missing file

    assert twrec.jobs.remux_only(cfg, path)
    job = load(path)
    assert media_names(path.parent) == ["foo-2026-01-02.mp4"] == [job["file"]]
    assert (path.parent / job["file"]).read_bytes() == MEDIA
    assert job["status"] == "ready" and not {"remuxed_from", "remux_to"} & set(job)
    assert ffmpeg.calls == (2 if n in (1, 2) else 1)  # a finished mp4 that is in place is not redone
    assert not twrec.jobs.remux_only(cfg, path)  # nothing left to do


def test_failed_remux_keeps_the_ts_and_is_not_repeated(make_cfg, make_job, ffmpeg):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    ffmpeg.ok = False
    assert twrec.jobs.remux_only(cfg, path)
    assert_ts_kept(path)
    assert not twrec.jobs.remux_only(cfg, path)
    assert ffmpeg.calls == 1


def assert_ts_kept(path):
    assert media_names(path.parent) == ["foo-2026-01-02.ts"]  # and no .part.mp4
    assert (path.parent / "foo-2026-01-02.ts").read_bytes() == MEDIA
    job = load(path)
    assert (job["status"], job["file"]) == ("attention", "foo-2026-01-02.ts")
    assert job["error"] and "\n" not in job["error"]


@pytest.mark.parametrize("keep", [0, 70_000, len(MEDIA) - 1])
def test_incomplete_mp4_is_discarded_even_if_ffmpeg_reports_success(make_cfg, make_job, ffmpeg, keep):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    ffmpeg.keep = keep
    assert twrec.jobs.remux_only(cfg, path)
    assert_ts_kept(path)


def test_ts_is_kept_if_the_mp4_cannot_be_checked(make_cfg, make_job, ffmpeg):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    ffmpeg.probe_ok = False
    assert twrec.jobs.remux_only(cfg, path)
    assert_ts_kept(path)


@pytest.mark.parametrize("warning, kept", [
    ("[in#0/mpegts @ 0x55] New audio stream with index 2 at pos:15839376 and DTS:22.7s", True),
    ("New video stream 0:2 at pos:15589524 and DTS:22.8s", True),  # older ffmpeg
    ("[mp4 @ 0x55] Non-monotonic DTS; previous: 960512, current: 958885; changing to 960513.", False),
])
def test_ts_is_kept_only_if_ffmpeg_warns_about_a_new_stream(make_cfg, make_job, ffmpeg, warning, kept):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    ffmpeg.stderr = f"some warning\n{warning}\nanother warning\n"
    assert twrec.jobs.remux_only(cfg, path)
    if kept:
        assert_ts_kept(path)
    else:
        assert media_names(path.parent) == ["foo-2026-01-02.mp4"]


def test_ts_is_kept_without_ffprobe(make_cfg, make_job, ffmpeg, monkeypatch):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "ffprobe" else f"/usr/bin/{name}")
    assert twrec.jobs.remux_only(cfg, path)
    assert_ts_kept(path)
    assert load(path)["error"] == "ffprobe not found"
    assert ffmpeg.calls == 0


@pytest.mark.parametrize("remux_mp4", ["true", "false"])  # turning it off later is not a decision about this file
def test_file_that_needs_attention_is_left_alone(make_cfg, make_job, ffmpeg, monkeypatch, remux_mp4):
    path = make_job(make_cfg("remux_mp4 = true"))
    ffmpeg.ok = False
    uploads = []
    monkeypatch.setattr(twrec.ia, "ia_upload", lambda *a: uploads.append(a))
    assert twrec.upload.process_job(make_cfg("remux_mp4 = true"), path, lambda *a: None)  # the remux fails here
    assert_ts_kept(path)
    before = path.read_bytes()
    cfg = make_cfg(f"remux_mp4 = {remux_mp4}")
    for retry in (False, True):
        assert not twrec.upload.process_job(cfg, path, lambda *a: None, retry=retry)
    assert not twrec.jobs.remux_only(cfg, path)
    twrec.jobs.reset_interrupted(path)
    assert path.read_bytes() == before
    assert uploads == [] and ffmpeg.calls == 1


@pytest.mark.parametrize("status", ["ready", "failed", "uploading"])
def test_ts_whose_remux_failed_in_an_older_version_is_not_uploaded(make_cfg, make_job, ffmpeg, status):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    twrec.jobs.finalize_job(cfg, path, load(path))
    twrec.util.write_json(path, {**load(path), "status": status, "remux_skipped": "foo-2026-01-02.ts"})
    assert twrec.upload.process_job(cfg, path, lambda *a: None)
    assert_ts_kept(path)
    assert "remux_skipped" not in load(path) and ffmpeg.calls == 0


@pytest.mark.parametrize("code", [255, -2, -15, -1])  # what ffmpeg or ffprobe exit with when told to stop
def test_stopping_twrec_during_a_remux_does_not_need_attention(make_cfg, make_job, ffmpeg, code):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    ffmpeg.ok, ffmpeg.code = False, code
    assert twrec.upload.process_job(cfg, path, lambda *a: None)  # would fail if it tried to upload the .ts
    assert load(path)["status"] == "ready" and media_names(path.parent) == ["foo-2026-01-02.ts"]
    ffmpeg.ok = True
    assert twrec.jobs.remux_only(cfg, path)
    assert media_names(path.parent) == ["foo-2026-01-02.mp4"]
    assert "interrupted" not in load(path)


def test_remux_is_not_interrupted_forever(make_cfg, make_job, ffmpeg):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    ffmpeg.ok, ffmpeg.code = False, 255
    while twrec.jobs.remux_only(cfg, path):
        assert ffmpeg.calls < 10
    assert ffmpeg.calls == twrec.jobs.MAX_INTERRUPTED
    assert_ts_kept(path)


# ───────────── twrec resolve ─────────────


@pytest.fixture
def attention(make_cfg, make_job, ffmpeg):
    """A recording whose remux failed; ffmpeg works again."""
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    ffmpeg.ok = False
    twrec.jobs.remux_only(cfg, path)
    assert_ts_kept(path)
    ffmpeg.ok = True
    return cfg, path


@pytest.fixture
def replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(twrec.jobs, "check_replacement", lambda mp4: None)
    mp4 = tmp_path / "fixed.mp4"
    mp4.write_bytes(b"fixed")
    return mp4


def resolve(cfg, file="foo-2026-01-02", use=None, upload_ts=False):
    twrec.cli.cmd_resolve(SimpleNamespace(config=str(cfg.path), file=file, use=use and str(use),
                                          upload_ts=upload_ts, retry=not (use or upload_ts)))


def assert_queued(path, file):
    job = load(path)
    assert (job["status"], job["file"]) == ("ready", file) and "attempts" not in job
    assert "error" not in job
    assert job["identifier"] == "foo-2026-01-02" and job["metadata"]["title"]


def test_resolve_retry(attention):
    cfg, path = attention
    resolve(cfg)
    assert_queued(path, "foo-2026-01-02.mp4")
    assert media_names(path.parent) == ["foo-2026-01-02.mp4"]


def test_resolve_retry_that_fails_again_still_needs_attention(attention, ffmpeg):
    cfg, path = attention
    ffmpeg.ok, ffmpeg.stderr = False, "a new problem"
    with pytest.raises(SystemExit, match="a new problem"):
        resolve(cfg)
    assert_ts_kept(path)
    assert "a new problem" in load(path)["error"]


def test_resolve_retry_never_queues_the_ts_if_remuxing_is_off(attention, make_cfg):
    path = attention[1]
    with pytest.raises(SystemExit, match="remux_mp4 is off"):
        resolve(make_cfg("remux_mp4 = false"))
    assert_ts_kept(path)


def test_resolve_upload_ts(attention, ffmpeg, monkeypatch):
    cfg, path = attention
    resolve(cfg, file=str(path.parent / "foo-2026-01-02.ts"), upload_ts=True)
    assert_queued(path, "foo-2026-01-02.ts")
    calls, names = ffmpeg.calls, []
    monkeypatch.setattr(twrec.ia, "ia_remote_files", lambda identifier: {})
    monkeypatch.setattr(twrec.ia, "ia_upload", lambda *a: names.append(a[-1]))
    assert not twrec.jobs.remux_only(cfg, path)
    assert twrec.upload.process_job(cfg, path, lambda *a: None)
    assert names == ["foo-2026-01-02.ts"] and ffmpeg.calls == calls
    (entry,) = twrec.jobs._verify_queue(cfg).values()
    assert entry["job"]["upload_ts"]  # so it is not remuxed if it must be uploaded again


def test_resolve_use_copies_the_mp4_and_keeps_both_originals(attention, replacement, capsys):
    cfg, path = attention
    resolve(cfg, use=replacement)
    assert_queued(path, "foo-2026-01-02.mp4")
    assert media_names(path.parent) == ["foo-2026-01-02.mp4", "foo-2026-01-02.ts"]
    assert (path.parent / "foo-2026-01-02.mp4").read_bytes() == replacement.read_bytes() == b"fixed"
    assert (path.parent / "foo-2026-01-02.ts").read_bytes() == MEDIA
    assert str(path.parent / "foo-2026-01-02.ts") in capsys.readouterr().out
    assert not twrec.jobs.remux_only(cfg, path)  # and the .ts stays
    assert [e["status"] for e in twrec.jobs.local_files(cfg)] == ["queued", "local only"]


def test_resolve_use_works_if_the_mp4_is_already_in_place(attention, replacement):
    cfg, path = attention
    replacement.rename(path.parent / "foo-2026-01-02.mp4")
    resolve(cfg, use=path.parent / "foo-2026-01-02.mp4")
    assert_queued(path, "foo-2026-01-02.mp4")
    assert media_names(path.parent) == ["foo-2026-01-02.mp4", "foo-2026-01-02.ts"]


def test_resolve_use_never_replaces_another_file(attention, replacement):
    cfg, path = attention
    other = path.parent / "foo-2026-01-02.mp4"
    other.write_bytes(b"other")
    resolve(cfg, use=replacement)
    assert_queued(path, "foo-2026-01-02_2.mp4")
    assert other.read_bytes() == b"other"


def test_resolve_use_refuses_another_recordings_file(attention, replacement, make_job):
    cfg, path = attention
    other = make_job(cfg, name="other", file="other.mp4", identifier="x", status="ready")
    replacement.rename(other.parent / "other.mp4")
    with pytest.raises(SystemExit, match="belongs to another recording"):
        resolve(cfg, use=other.parent / "other.mp4")
    assert load(path)["status"] == "attention"


def test_resolve_use_that_cannot_be_copied_changes_nothing(attention, replacement, monkeypatch):
    cfg, path = attention

    def copyfile(src, dst):
        Path(dst).write_bytes(b"fi")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copyfile", copyfile)
    with pytest.raises(SystemExit, match="No space left"):
        resolve(cfg, use=replacement)
    assert_ts_kept(path)


def test_resolve_only_touches_jobs_that_need_attention(attention, make_job):
    cfg, path = attention
    other = make_job(cfg, name="rec_2", status="ready", identifier="x")
    with pytest.raises(SystemExit, match="No file that needs attention"):
        resolve(cfg, file="rec_2", upload_ts=True)
    with pytest.raises(ValueError, match="does not need attention"):  # resolved since it was listed
        twrec.jobs.resolve_job(cfg, other, upload_ts=True)
    assert "upload_ts" not in load(other)


def test_resolve_leaves_a_busy_job_alone(attention):
    cfg, path = attention
    lock = twrec.util.try_lock(twrec.jobs.lock_path(path))
    try:
        with pytest.raises(SystemExit, match="busy"):
            resolve(cfg, upload_ts=True)
    finally:
        twrec.util.unlock(lock)
    assert_ts_kept(path)


def test_resolve_asks_for_the_path_if_several_files_match(attention, make_job, ffmpeg):
    cfg, path = attention
    other = make_job(cfg, login="bar", file="foo-2026-01-02.ts", status="attention", identifier="x")
    with pytest.raises(SystemExit, match="Several files match"):
        resolve(cfg, upload_ts=True)
    assert load(path)["status"] == load(other)["status"] == "attention"


def test_ts_is_deleted_only_after_the_mp4_and_the_renames_are_on_disk(make_cfg, make_job, ffmpeg, monkeypatch):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    events = []
    real_fsync, real_unlink = twrec.jobs.fsync_path, Path.unlink

    def fsync(p):
        events.append(("fsync", p.name))
        real_fsync(p)

    def unlink(self, missing_ok=False):
        events.append(("unlink", self.name))
        real_unlink(self, missing_ok)

    monkeypatch.setattr(twrec.jobs, "fsync_path", fsync)
    monkeypatch.setattr(Path, "unlink", unlink)
    assert twrec.jobs.remux_only(cfg, path)
    assert events == [("fsync", "foo-2026-01-02.part.mp4"), ("fsync", "foo"), ("unlink", "foo-2026-01-02.ts")]


def test_ffmpeg_inherits_the_job_lock(make_cfg, make_job, ffmpeg, monkeypatch):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    fds = []
    real = twrec.jobs.try_lock

    def try_lock(p, block=False):
        fd = real(p, block)
        if p == twrec.jobs.lock_path(path):
            fds.append(fd)
        return fd

    monkeypatch.setattr(twrec.jobs, "try_lock", try_lock)
    assert twrec.jobs.remux_only(cfg, path)
    assert ffmpeg.kwargs["pass_fds"] == tuple(fds)


needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")


def make_ts(path, *args, seconds=4, inputs=()):
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc=s=320x180:r=30", "-f", "lavfi", "-i", "sine", *inputs, "-t", str(seconds), "-c:v", "mpeg4",
                    "-c:a", "aac", *args, str(path)], check=True)
    return path.read_bytes()


@needs_ffmpeg
@pytest.mark.parametrize("damage", ["none", "timestamp jump", "lost packets"])
def test_real_ffmpeg_remuxes_normal_live_recordings(tmp_path, damage):
    data = make_ts(tmp_path / "a.ts")
    if damage == "timestamp jump":
        data += make_ts(tmp_path / "b.ts", "-output_ts_offset", "100")
    elif damage == "lost packets":
        packets = [data[i:i + 188] for i in range(0, len(data), 188)]
        # Video (PID 0x100) and not the start of a frame. Not audio: ffmpeg itself refuses to copy broken AAC
        lose = [i for i, p in enumerate(packets) if (p[1] & 0x5f, p[2]) == (0x01, 0x00)]
        middle = len(lose) // 2
        for i in reversed(lose[middle:middle + 3]):
            del packets[i]
        data = b"".join(packets)
    src = tmp_path / "rec.ts"
    src.write_bytes(data)
    tmp = twrec.jobs.remux(src)
    assert tmp and tmp.stat().st_size > 0

    tmp.write_bytes(tmp.read_bytes()[:-len(data) // 3])  # +faststart: the header still states the full length
    with pytest.raises(ValueError):
        twrec.jobs.check_remux(src, tmp)


def mp4_boxes(data):
    """The names of the top-level boxes. Fails unless they fill the file exactly."""
    names, pos = [], 0
    while pos < len(data):
        size, name = int.from_bytes(data[pos:pos + 4], "big"), data[pos + 4:pos + 8]
        if size == 1:
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
        assert size >= 8 and pos + size <= len(data), f"invalid {name} box at {pos}, after {names}"
        names.append(name)
        pos += size
    return names


def crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = (crc << 1 ^ (0x04C11DB7 if crc & 0x80000000 else 0)) & 0xFFFFFFFF
    return crc.to_bytes(4, "big")


def as_timed_id3(data):
    """Turn the private data stream of a .ts by ffmpeg into timed_id3 by changing its entry in the PMT."""
    descriptor = b"\x26\x0d\xff\xffID3 \xffID3 \x00\x0f"  # metadata in ID3 format
    out = []
    for i in range(0, len(data), 188):
        p = data[i:i + 188]
        if (p[1] & 0x5F, p[2]) == (0x50, 0x00):  # the PMT (PID 0x1000)
            start = 5 + p[4]
            end = start + 3 + ((p[start + 1] & 0x0F) << 8 | p[start + 2]) - 4  # where the CRC is
            pos = start + 12 + ((p[start + 10] & 0x0F) << 8 | p[start + 11])
            section = bytearray(p[start:pos])
            while pos < end:
                size = 5 + ((p[pos + 3] & 0x0F) << 8 | p[pos + 4])
                if p[pos] == 0x06:  # private data -> metadata
                    section += b"\x15" + p[pos + 1:pos + 3] + bytes([0xF0, len(descriptor)]) + descriptor
                else:
                    section += p[pos:pos + size]
                pos += size
            section[1:3] = (0xB000 | len(section) + 4 - 3).to_bytes(2, "big")
            p = (p[:start] + section + crc32_mpeg(section)).ljust(188, b"\xff")
            assert len(p) == 188
        out.append(p)
    return b"".join(out)


@needs_ffmpeg
def test_real_ffmpeg_leaves_out_timed_id3(tmp_path):
    """Twitch's timed_id3 must not end up in the mp4, which would then be malformed."""
    (tmp_path / "data").write_bytes(b"x" * 20000)
    src = tmp_path / "rec.ts"
    src.write_bytes(as_timed_id3(make_ts(
        src, "-map", "0", "-map", "1", "-map", "2", "-c:d", "copy",
        inputs=("-f", "data", "-i", str(tmp_path / "data")))))
    probed = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0",
                             str(src)], capture_output=True, text=True, check=True)
    assert "timed_id3" in probed.stdout.split()
    assert mp4_boxes(twrec.jobs.remux(src).read_bytes()) == [b"ftyp", b"moov", b"free", b"mdat"]


# (ffmpeg options for the first and last part, for the middle part, whether the .ts must be kept)
@needs_ffmpeg
@pytest.mark.parametrize("ends, middle, kept", [
    ([], [], False),
    ([], ["-mpegts_start_pid", "0x200", "-mpegts_pmt_start_pid", "0x1100"], True),
    ([], ["-streamid", "1:0x300"], True),
    (["-an"], [], True),
], ids=["no change", "new video and audio PIDs", "new audio PID", "audio only in the middle"])
def test_real_ffmpeg_streams_that_start_mid_file(make_cfg, make_job, caplog, ends, middle, kept):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    src = path.parent / load(path)["file"]
    # ffmpeg looks for streams in about the first 5 MB or few seconds, and near the end of the file. The
    # middle part must be out of its reach (4 s parts are too short), so each is 8 s, padded to 8 MB
    data = b"".join(make_ts(path.parent / "part.tmp.ts", "-muxrate", "8M", "-output_ts_offset", str(8 * i), *args,
                            seconds=8) for i, args in enumerate((ends, middle, ends)))
    (path.parent / "part.tmp.ts").unlink()
    src.write_bytes(data)
    assert twrec.jobs.remux_only(cfg, path)
    # Checked by its message: ffmpeg failing for another reason would not test this
    assert ("ffmpeg left out a stream that starts mid-file" in caplog.text) == kept
    (name,) = media_names(path.parent)
    assert name == ("foo-2026-01-02.ts" if kept else "foo-2026-01-02.mp4")
    if kept:
        assert (path.parent / name).read_bytes() == data


# (ffmpeg options for each part, what the reason must mention; None = remuxed as usual)
@needs_ffmpeg
@pytest.mark.parametrize("parts, reason", [
    ([["-ar", "48000"]] * 3, None),
    ([["-ar", "48000"], ["-ar", "44100"]], ["48000 Hz", "44100 Hz"]),
    ([["-ar", "48000"], ["-ar", "44100"], ["-ar", "48000"]], ["48000 Hz", "44100 Hz"]),  # both ends are the same
    ([["-ac", "1"], ["-ac", "2"]], ["channel configuration 1", "channel configuration 2"]),
    ([["-an"]], None),
    ([["-c:a", "mp2"]], ["checking the audio format"]),  # not AAC, so it cannot be checked
], ids=["no change", "new sample rate", "new sample rate in the middle", "mono to stereo", "no audio", "not AAC"])
def test_real_ffmpeg_audio_format_changes(make_cfg, make_job, parts, reason):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    src = path.parent / load(path)["file"]
    data = b"".join(make_ts(path.parent / "part.tmp.ts", "-output_ts_offset", str(2 * i), *args, seconds=2)
                    for i, args in enumerate(parts))
    (path.parent / "part.tmp.ts").unlink()
    src.write_bytes(data)
    assert twrec.jobs.remux_only(cfg, path)
    job = load(path)
    if reason is None:
        assert (job["status"], media_names(path.parent)) == ("ready", ["foo-2026-01-02.mp4"])
    else:
        assert (job["status"], media_names(path.parent)) == ("attention", ["foo-2026-01-02.ts"])
        assert all(text in job["error"] for text in reason)
        assert (path.parent / job["file"]).read_bytes() == data


@needs_ffmpeg
def test_every_audio_stream_is_checked(tmp_path):
    for name, second in (("a", "48000"), ("b", "44100")):  # only the second audio stream changes
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine", "-t", "2",
                        "-map", "0", "-map", "0", "-c:a", "aac", "-ar:a:0", "48000", "-ar:a:1", second,
                        str(tmp_path / f"{name}.ts")], check=True)
    a, b = ((tmp_path / f"{name}.ts").read_bytes() for name in "ab")
    src = tmp_path / "rec.ts"
    for data, ok in ((a + a, True), (a + b, False)):
        src.write_bytes(data)
        packets = twrec.jobs.count_packets(src)["audio"]
        if ok:
            twrec.jobs.check_audio_format(src, packets)
        else:
            with pytest.raises(ValueError, match="changes mid-file.*44100 Hz"):
                twrec.jobs.check_audio_format(src, packets)


@needs_ffmpeg
def test_audio_format_is_not_accepted_if_only_part_of_it_was_read(tmp_path):
    src = tmp_path / "rec.ts"
    make_ts(src)
    packets = twrec.jobs.count_packets(src)["audio"]
    twrec.jobs.check_audio_format(src, packets)
    with pytest.raises(ValueError, match=f"read {packets} of {packets + 1} frames"):
        twrec.jobs.check_audio_format(src, packets + 1)


def adts_frame(size, rate=3):
    return bytes([0xFF, 0xF1, 1 << 6 | rate << 2, 2 << 6 | size >> 11, size >> 3 & 0xFF, (size & 7) << 5 | 0x1F,
                  0xFC]) + b"\xff" * (size - 7)


class SmallReads(io.BytesIO):
    """Returns a few bytes at a time, so that headers and frames are split between reads."""

    def read(self, n=-1):
        return super().read(5)


@pytest.mark.parametrize("stream", [io.BytesIO, SmallReads])
def test_read_adts(stream):
    data = adts_frame(7) + adts_frame(300) + adts_frame(8191) + adts_frame(20, rate=4)
    assert twrec.jobs.read_adts(stream(data)) == {(1, 3, 2): 3, (1, 4, 2): 1}
    assert twrec.jobs.read_adts(stream(b"")) == {}
    for bad, error in ((data[:-1], "incomplete"), (data + b"\xff", "incomplete"), (data + b"x" * 7, "invalid"),
                       (adts_frame(300)[:100] + data, "invalid"), (adts_frame(7)[:4] + b"\0\x1f\xfc", "invalid")):
        with pytest.raises(ValueError, match=error):
            twrec.jobs.read_adts(stream(bad))


@needs_ffmpeg
def test_check_replacement(tmp_path):
    ts = tmp_path / "a.ts"
    make_ts(ts, seconds=1)

    def convert(name, *args):
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(ts), "-c", "copy", *args,
                        str(tmp_path / name)], check=True)
        return tmp_path / name

    twrec.jobs.check_replacement(convert("plain.mp4"))  # no faststart, so it cannot be read from a pipe
    twrec.jobs.check_replacement(convert("fast.mp4", "-movflags", "+faststart"))
    ts.with_name("renamed.mp4").write_bytes(ts.read_bytes())
    tmp_path.joinpath("junk.mp4").write_bytes(b"junk" * 1000)
    for bad, error in ((convert("silent.mp4", "-an"), "both video and audio"),
                       (tmp_path / "renamed.mp4", "not an mp4"),
                       (tmp_path / "junk.mp4", "ffprobe failed"), (tmp_path / "missing.mp4", "ffprobe failed")):
        with pytest.raises(ValueError, match=error):
            twrec.jobs.check_replacement(bad)


@needs_ffmpeg
def test_stopped_ffprobe_is_an_interruption(tmp_path, monkeypatch):
    src = tmp_path / "a.ts"
    src.write_bytes(make_ts(src, seconds=1) * 20)
    real, procs = shutil.copyfileobj, []

    class Child(twrec.util.Child):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            procs.append(self)

    def copyfileobj(f, pipe, size):
        procs[-1].send_signal(signal.SIGINT)
        procs[-1].wait()
        real(f, pipe, size)

    monkeypatch.setattr(twrec.jobs, "Child", Child)
    monkeypatch.setattr(shutil, "copyfileobj", copyfileobj)
    with pytest.raises(twrec.jobs.Interrupted):
        twrec.jobs.count_packets(src)


@needs_ffmpeg
def test_read_error_is_not_taken_for_the_end_of_the_file(tmp_path, monkeypatch):
    src = tmp_path / "rec.ts"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=30",
                    "-t", "4", "-c:v", "mpeg4", str(src)], check=True)
    assert twrec.jobs.count_packets(src) == {"video": 120}

    class BadSector:
        def __init__(self, *args):
            self.f = open(*args)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

        def read(self, n):
            if self.f.tell():
                raise OSError(5, "Input/output error")
            return self.f.read(src.stat().st_size // 2)

    monkeypatch.setattr(twrec.jobs, "open", BadSector, raising=False)
    with pytest.raises(OSError):
        twrec.jobs.count_packets(src)


# ───────────── processes that outlive twrec ─────────────


def test_job_stays_locked_while_a_child_process_still_uses_it(make_cfg, make_job, ffmpeg):
    cfg = make_cfg("remux_mp4 = true")
    path = make_job(cfg)
    lock = twrec.util.try_lock(twrec.jobs.lock_path(path))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=(lock,))
    try:
        os.close(lock)  # as when twrec dies
        assert not twrec.jobs.remux_only(cfg, path)
        (entry,) = twrec.jobs.local_files(cfg)
        assert "busy" in twrec.jobs.delete_entry(entry)
        assert media_names(path.parent) == ["rec_1.ts"]
    finally:
        child.kill()
        child.wait()
    assert twrec.jobs.remux_only(cfg, path)
    assert media_names(path.parent) == ["foo-2026-01-02.mp4"]


def test_job_without_media_is_removed(make_cfg, make_job):
    cfg = make_cfg()
    path = make_job(cfg)
    (path.parent / "rec_1.ts").unlink()
    assert twrec.jobs.prepare_job(cfg, path, load(path)) is None
    assert not path.exists()
