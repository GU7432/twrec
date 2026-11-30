"""Finalizing (naming) and remuxing, including recovery after an interruption at any point."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import twrec.jobs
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
    state = SimpleNamespace(ok=True, calls=0, keep=None, probe_ok=True, stderr="", kwargs={})

    def run(cmd, **kwargs):
        state.calls += 1
        state.kwargs = kwargs
        if state.ok:
            Path(cmd[-1]).write_bytes(Path(cmd[cmd.index("-i") + 1]).read_bytes()[:state.keep])
        return SimpleNamespace(returncode=0 if state.ok else 1, stderr=state.stderr)

    def count_packets(path):
        if not state.probe_ok:
            raise ValueError("ffprobe failed")
        return {"video": path.stat().st_size}

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(twrec.jobs, "count_packets", count_packets)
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
    assert media_names(path.parent) == ["foo-2026-01-02.ts"]
    assert load(path)["status"] == "ready"
    assert not twrec.jobs.remux_only(cfg, path)
    assert ffmpeg.calls == 1


def assert_ts_kept(path):
    assert media_names(path.parent) == ["foo-2026-01-02.ts"]  # and no .part.mp4
    assert (path.parent / "foo-2026-01-02.ts").read_bytes() == MEDIA
    job = load(path)
    assert (job["status"], job["file"]) == ("ready", "foo-2026-01-02.ts")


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
    assert ffmpeg.calls == 0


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


def make_ts(path, *args, seconds=4):
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc=s=320x180:r=30", "-f", "lavfi", "-i", "sine", "-t", str(seconds), "-c:v", "mpeg4",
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
