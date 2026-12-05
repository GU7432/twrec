"""Files too long for one YouTube video (12 hours, 256 GB): checking the length before the upload, and
either blocking the upload (too_long = "block") or uploading the file in parts (too_long = "split"),
which together have to be exactly the original: every packet in exactly one part."""

import json
import re
import shutil
import subprocess
from collections import defaultdict
from types import SimpleNamespace

import pytest
import requests

import twrec.cli
import twrec.config
import twrec.jobs
import twrec.upload
import twrec.util
import twrec.web
import twrec.youtube
from conftest import load
from test_targets import BOTH, FakeYouTube, no_progress, resp

HOUR = 3600
LONG = 13 * HOUR  # longer than the default max_duration (11h55m)

needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                  reason="needs ffmpeg and ffprobe")


def any_progress(sent, total, phase=None, part=None):
    pass


def yt_state(path) -> dict:
    return load(path)["targets"]["youtube"]


@pytest.fixture
def long_yt(make_cfg, make_job, clock, monkeypatch):
    """A YouTube-only job whose (fake) file is `duration` long, with a fake YouTube."""
    def make(extra="", duration=LONG):
        twrec.youtube._tokens.clear()
        cfg = make_cfg(ia=f"enabled = false\n{BOTH}{extra}")
        cfg.yt_token_file.write_text(json.dumps({"refresh_token": "rt", "client_id": "cid"}))
        path = make_job(cfg)
        from conftest import MEDIA
        f = FakeYouTube(len(MEDIA))
        f.cfg, f.path, f.duration, f.probes, f.titles = cfg, path, duration, [], []

        def request(method, url, headers=None, data=None, params=None, timeout=None):
            if method == "POST" and not f.error:
                f.titles.append(json.loads(data)["snippet"]["title"])
            return f.request(method, url, headers, data, params, timeout)

        def media_duration(p):
            f.probes.append(p.name)
            return f.duration

        monkeypatch.setattr(twrec.youtube, "CHUNK", 30_000)
        monkeypatch.setattr(requests, "post", f.post)
        monkeypatch.setattr(requests, "request", request)
        monkeypatch.setattr(twrec.youtube, "media_duration", media_duration)
        return f

    return make


# ───────────── Settings ─────────────


def test_length_settings(make_cfg):
    cfg = make_cfg(ia="[youtube]")
    assert (cfg.yt_max_duration, cfg.yt_too_long) == (11 * HOUR + 55 * 60, "split")
    cfg = make_cfg(ia='[youtube]\nmax_duration = "6h"\ntoo_long = "Block"')
    assert (cfg.yt_max_duration, cfg.yt_too_long) == (6 * HOUR, "block")
    assert make_cfg(ia='[youtube]\nmax_duration = ""').yt_max_duration == 0  # no check
    with pytest.raises(SystemExit, match="max_duration"):
        make_cfg(ia='[youtube]\nmax_duration = "12h1s"')
    with pytest.raises(SystemExit, match="max_duration"):
        make_cfg(ia='[youtube]\nmax_duration = "soon"')
    with pytest.raises(SystemExit, match="max_duration"):
        make_cfg(ia="[youtube]\nmax_duration = -1")
    with pytest.raises(SystemExit, match="max_duration"):
        make_cfg(ia="[youtube]\nmax_duration = true")
    with pytest.raises(SystemExit, match="too_long"):
        make_cfg(ia='[youtube]\ntoo_long = "skip"')


def test_default_config_has_the_length_settings(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(twrec.config.DEFAULT_CONFIG, "utf-8")
    cfg = twrec.config.Config(path)
    assert (cfg.yt_max_duration, cfg.yt_too_long) == (42900, "split")


@pytest.mark.parametrize("duration, size, parts", [
    (None, 1, 1),  # length unknown: uploaded as it is
    (0, 1, 1),
    (6 * HOUR, 1, 1),  # exactly max_duration is fine
    (6 * HOUR + 1, 1, 2),
    (12 * HOUR, 1, 2),
    (18 * HOUR + 1, 1, 4),
    (HOUR, twrec.youtube.MAX_BYTES, 1),
    (HOUR, twrec.youtube.MAX_BYTES + 1, 2),  # too large, though short enough
])
def test_parts_needed(make_cfg, duration, size, parts):
    cfg = make_cfg(ia='[youtube]\nmax_duration = "6h"')
    assert twrec.youtube.parts_needed(cfg, duration, size) == parts


def test_no_length_check_with_max_duration_off(make_cfg):
    cfg = make_cfg(ia='[youtube]\nmax_duration = 0')
    assert twrec.youtube.parts_needed(cfg, 100 * HOUR, 1) == 1


@pytest.mark.parametrize("s, seconds", [
    ("PT6H0M2S", 21602), ("PT59S", 59), ("P1DT2H", 93600), ("PT0S", 0), ("P0D", 0), ("", None), ("PT", None),
])
def test_iso_duration(s, seconds):
    assert twrec.youtube.iso_duration(s) == seconds


# ───────────── Short enough ─────────────


@pytest.mark.parametrize("duration", [HOUR, 11 * HOUR + 55 * 60, None])
def test_file_short_enough_is_uploaded_as_one_video(long_yt, duration):
    f = long_yt(duration=duration)
    assert twrec.upload.process_job(f.cfg, f.path, no_progress)
    assert (f.sessions, f.inserts) == (1, 1)
    assert f.titles == ["Foo 2026-01-02 | Hello"]
    (entry,) = twrec.jobs._verify_queue(f.cfg).values()
    assert entry["targets"]["youtube"]["video_id"] == "v1" and "videos" not in entry["targets"]["youtube"]


def test_length_is_read_once(long_yt):
    f = long_yt(duration=HOUR)
    f.cut = [2, 3, 4, 5, 6, 7]  # the upload fails for now
    assert twrec.upload.process_job(f.cfg, f.path, no_progress)
    assert yt_state(f.path)["probe"]["duration"] == HOUR
    f.cut = []
    assert twrec.upload.process_job(f.cfg, f.path, no_progress, retry=True)
    assert len(f.probes) == 1 and f.inserts == 1


def test_unreadable_length_is_uploaded_unchecked(long_yt, monkeypatch, caplog):
    f = long_yt()

    def fails(p):
        raise ValueError("ffprobe failed (1): Invalid data")

    monkeypatch.setattr(twrec.youtube, "media_duration", fails)
    assert twrec.upload.process_job(f.cfg, f.path, no_progress)
    assert f.inserts == 1
    assert "without checking it" in caplog.text


# ───────────── too_long = "block" ─────────────


def test_too_long_file_is_blocked_without_using_quota(long_yt, clock, capsys):
    f = long_yt('too_long = "block"\n')
    assert twrec.upload.process_job(f.cfg, f.path, no_progress)
    state = yt_state(f.path)
    assert state["status"] == "failed" and state["blocked"] == twrec.youtube.policy(f.cfg)
    assert "13:00:00 long, over max_duration 11:55:00" in state["error"]
    assert "next_try" not in state
    assert f.sessions == 0

    clock.now += 30 * 86400  # not retried by itself, however long it waits
    assert not twrec.upload.process_job(f.cfg, f.path, no_progress)
    assert f.sessions == 0 and len(f.probes) == 1
    assert f.path.exists() and (f.cfg.output_dir / "foo" / "foo-2026-01-02.ts").exists()  # kept locally

    # Every view says it, and why
    capsys.readouterr()
    twrec.cli.cmd_status(SimpleNamespace(config=str(f.cfg.path)))
    out = capsys.readouterr().out
    assert "Blocked" in out and "13:00:00 long" in out and "failed (will retry): 0" in out
    (queued,) = twrec.web.web_snapshot(f.cfg)["queue"]
    (t,) = queued["targets"]
    assert t["blocked"] and "next_try_in" not in t and "13:00:00 long" in t["error"]
    (file,) = twrec.web.web_files(f.cfg)["files"]
    assert file["targets"][0]["blocked"]


def test_blocked_file_is_tried_again_by_hand(long_yt):
    f = long_yt('too_long = "block"\n')
    twrec.upload.process_job(f.cfg, f.path, no_progress)
    assert twrec.upload.process_job(f.cfg, f.path, no_progress, retry=True)  # `twrec upload --retry`
    assert yt_state(f.path)["blocked"] and f.sessions == 0  # still too long
    assert twrec.jobs.retry_job(f.cfg, f.path) == ["youtube"]  # the page's "Retry now"
    assert "blocked" not in yt_state(f.path)
    f.duration = HOUR  # e.g. the user put a shorter file in its place: the length is read again
    job = load(f.path)
    job["targets"]["youtube"].pop("probe")
    twrec.util.write_json(f.path, job)
    assert twrec.upload.process_job(f.cfg, f.path, no_progress)
    assert f.inserts == 1 and not f.path.exists()


def test_blocked_file_waits_until_the_settings_change(long_yt, monkeypatch):
    f = long_yt('too_long = "block"\n')
    twrec.upload.process_job(f.cfg, f.path, no_progress)
    state = yt_state(f.path)
    assert twrec.upload.is_blocked(f.cfg, "youtube", state)
    monkeypatch.setattr(f.cfg, "yt_too_long", "split")
    assert not twrec.upload.is_blocked(f.cfg, "youtube", state)
    assert twrec.upload.is_due(f.cfg, "youtube", state, 0)
    assert not twrec.web.web_snapshot(f.cfg)["queue"][0]["targets"][0].get("blocked")
    assert not twrec.web.web_files(f.cfg)["files"][0]["targets"][0].get("blocked")
    monkeypatch.setattr(f.cfg, "yt_too_long", "block")
    monkeypatch.setattr(f.cfg, "yt_max_duration", 14 * HOUR)
    assert twrec.upload.is_due(f.cfg, "youtube", state, 0)
    assert not twrec.web.web_snapshot(f.cfg)["queue"][0]["targets"][0].get("blocked")


# ───────────── too_long = "split", with the real ffmpeg ─────────────


def make_video(path, seconds=20, ts_offset=None):
    """A video with B-frames (decode order differs from display order), a keyframe every 2 s, and audio."""
    extra = ["-movflags", "+faststart"] if path.suffix == ".mp4" else []
    if ts_offset is not None:
        extra += ["-output_ts_offset", str(ts_offset)]
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(seconds),
                    "-g", "60", "-bf", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    *extra, str(path)], check=True)


@pytest.fixture(scope="session")
def videos(tmp_path_factory):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("needs ffmpeg and ffprobe")
    folder = tmp_path_factory.mktemp("videos")
    out = {}
    for suffix in (".mp4", ".ts"):
        make_video(folder / f"src{suffix}")
        out[suffix] = (folder / f"src{suffix}").read_bytes()
    return out


def packets(data: bytes, fmt_args=()) -> dict:
    """Every video and audio packet of a file: {"video": [(size, md5), ...], "audio": [...]}."""
    out = subprocess.run(["ffmpeg", "-v", "error", *fmt_args, "-i", "pipe:0", "-map", "0:v", "-map", "0:a",
                          "-c", "copy", "-f", "framemd5", "-"], input=data, stdout=subprocess.PIPE, check=True)
    per = defaultdict(list)
    for line in out.stdout.decode().splitlines():
        if not line.startswith("#"):
            f = [x.strip() for x in line.split(",")]
            per["video" if f[0] == "0" else "audio"].append((f[4], f[5]))
    return dict(per)


class StreamingYouTube:
    """YouTube's resumable upload protocol, also for uploads whose size is only told at the end."""

    def __init__(self):
        self.sessions = []  # each: {"url", "title", "data", "total", "id"}
        self.drop = set()  # numbers of PUTs whose connection drops half-way
        self.reject_unknown = False
        self.fail_from = None  # PUTs to this session and later ones fail
        self.puts = 0
        self.on_put = None

    def post(self, url, data=None, timeout=None):
        return resp(200, {"access_token": "at", "expires_in": 3600})

    def request(self, method, url, headers=None, data=None, params=None, timeout=None):
        if method == "POST":
            n = len(self.sessions) + 1
            total = headers.get("X-Upload-Content-Length")
            self.sessions.append({"url": f"https://upload/s{n}", "title": json.loads(data)["snippet"]["title"],
                                  "data": bytearray(), "total": int(total) if total else None, "id": None})
            return resp(200, headers={"Location": f"https://upload/s{n}"})
        if method == "GET":
            raise AssertionError("unexpected GET")
        s = next(x for x in self.sessions if x["url"] == url)
        m = re.fullmatch(r"bytes (\*|(\d+)-(\d+))/(\*|\d+)", headers["Content-Range"])
        if m[4] != "*":
            assert s["total"] in (None, int(m[4]))
            s["total"] = int(m[4])
        if m[1] == "*":
            return self.state(s)
        self.puts += 1
        if self.on_put:
            self.on_put(self.puts)
        assert s["id"] is None, "bytes sent to a finished upload"
        if self.fail_from and len(self.sessions) >= self.fail_from:
            raise requests.ConnectionError("down")
        if m[4] == "*" and self.reject_unknown:
            return resp(400, {"error": {"errors": [{"reason": "badContent"}], "message": "size required"}})
        start, end = int(m[2]), int(m[3])
        assert start == len(s["data"]), "the chunk does not start where YouTube is"
        if self.puts in self.drop:
            s["data"] += data.read(len(data) // 2)  # YouTube keeps what arrived
            raise requests.ConnectionError("reset")
        while chunk := data.read(1 << 20):
            s["data"] += chunk
        assert len(s["data"]) == end + 1
        return self.state(s)

    def state(self, s):
        if s["total"] is not None and len(s["data"]) >= s["total"]:
            assert len(s["data"]) == s["total"]
            s["id"] = s["id"] or "v" + s["url"][-1]
            return resp(201, {"id": s["id"]})
        return resp(308, headers={"Range": f"bytes=0-{len(s['data']) - 1}"} if s["data"] else {})

    def videos(self):
        return [s for s in self.sessions if s["id"]]


@pytest.fixture
def split_yt(make_cfg, make_job, videos, clock, monkeypatch):
    """A YouTube-only job for a real 20 s video, with max_duration 8 s (so: 3 parts), and a fake YouTube."""
    def make(suffix=".mp4", extra=""):
        twrec.youtube._tokens.clear()
        cfg = make_cfg(ia=f'enabled = false\n{BOTH}max_duration = "8s"\n{extra}')
        cfg.yt_token_file.write_text(json.dumps({"refresh_token": "rt", "client_id": "cid"}))
        path = make_job(cfg)
        (path.parent / "rec_1.ts").unlink()
        (path.parent / f"rec_1{suffix}").write_bytes(videos[suffix])
        job = load(path)
        job["file"] = f"rec_1{suffix}"
        twrec.util.write_json(path, job)
        y = StreamingYouTube()
        y.cfg, y.path, y.original = cfg, path, videos[suffix]
        y.media = path.parent / f"foo-2026-01-02{suffix}"
        monkeypatch.setattr(twrec.youtube, "CHUNK", 32 * 1024)
        monkeypatch.setattr(requests, "post", y.post)
        monkeypatch.setattr(requests, "request", y.request)
        return y

    return make


def assert_exact(y, n=3):
    """The videos together have exactly the packets of the original, each part starting with a keyframe."""
    vids = y.videos()
    assert len(vids) == n
    joined = defaultdict(list)
    for s in vids:
        for kind, pk in packets(bytes(s["data"])).items():
            joined[kind] += pk
        first = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
                                "-show_entries", "packet=flags", "-of", "csv=p=0", "-i", "pipe:0"],
                               input=bytes(s["data"]), stdout=subprocess.PIPE, check=True).stdout.decode()
        assert first.startswith("K"), "a part does not start with a keyframe"
    original = y.original
    if y.media.suffix == ".ts":  # in an mp4, H.264 and AAC are framed differently: compare with all of it as one
        original = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-map", "0:v", "-map", "0:a", "-c", "copy",
                                   "-bsf:a", "aac_adtstoasc",
                                   *twrec.youtube.FMP4, "pipe:1"], input=original, stdout=subprocess.PIPE,
                                  check=True).stdout
    assert dict(joined) == packets(original)


def test_too_long_file_is_uploaded_in_exact_parts(split_yt):
    y = split_yt()
    seen = []

    def progress(sent, total, phase=None, part=None):
        seen.append((phase, part))

    assert twrec.upload.process_job(y.cfg, y.path, progress)
    assert_exact(y)
    assert [s["title"] for s in y.sessions] == [f"Foo 2026-01-02 | Hello ({i}/3)" for i in (1, 2, 3)]
    assert all(s["total"] == len(s["data"]) for s in y.sessions)  # the size was only told at the end
    assert [x for x in dict.fromkeys(seen) if x[0]] == [("uploading", f"{i}/3") for i in (1, 2, 3)]
    (entry,) = twrec.jobs._verify_queue(y.cfg).values()
    info = entry["targets"]["youtube"]
    assert (info["video_id"], info["videos"]) == ("v1", ["v1", "v2", "v3"])
    # cut just before the keyframes at 8 and 14 s (one every 2 s)
    assert [round(d) for d in info["durations"]] == [8, 6, 6] and sum(info["durations"]) == pytest.approx(20, abs=0.1)
    assert [p.name for p in y.media.parent.iterdir()] == [y.media.name]  # nothing was written to disk
    views = twrec.web.target_views([{"target": "youtube", "status": "done", **info}], 0)
    assert views[0]["links"] == [f"https://youtu.be/v{i}" for i in (1, 2, 3)]


def test_ts_file_is_uploaded_in_exact_parts(split_yt):
    y = split_yt(".ts")
    assert twrec.upload.process_job(y.cfg, y.path, any_progress)
    assert_exact(y)


@needs_ffmpeg
def test_ts_with_large_start_time_is_uploaded_in_exact_parts(split_yt, tmp_path):
    """Twitch .ts recordings start at the stream's PTS (often thousands of seconds): input -ss / -to must
    be relative to start_time, both below and above MARGIN."""
    src = tmp_path / "offset.ts"
    make_video(src, seconds=40, ts_offset=5000)
    data = src.read_bytes()
    y = split_yt(".ts")
    y.cfg.yt_max_duration = 15
    (y.path.parent / "rec_1.ts").write_bytes(data)
    y.original = data
    assert twrec.upload.process_job(y.cfg, y.path, any_progress)
    assert_exact(y, n=3)


def test_zero_duration_over_size_limit_fails_cleanly(long_yt, monkeypatch):
    f = long_yt(duration=0.0)
    monkeypatch.setattr(twrec.youtube, "MAX_BYTES", 1)
    assert twrec.upload.process_job(f.cfg, f.path, no_progress)
    state = yt_state(f.path)
    assert state["status"] == "failed" and "cannot read its length" in state["error"]
    assert f.sessions == 0


def test_dropped_connection_carries_on(split_yt, clock):
    y = split_yt()
    y.drop = {2, 6}
    assert twrec.upload.process_job(y.cfg, y.path, any_progress)
    assert len(y.sessions) == 3  # no part started over
    assert_exact(y)
    assert clock.sleeps == [30, 30]


def test_restart_carries_on_with_the_same_session(split_yt):
    y = split_yt()
    stop_at = {"n": None}

    def on_put(n):  # stop during part 2
        if len(y.sessions) == 2 and len(y.sessions[1]["data"]) > 0 and stop_at["n"] is None:
            stop_at["n"] = n
            twrec.util.STOP.set()

    y.on_put = on_put
    with pytest.raises(twrec.util.Stopped):
        twrec.upload.process_job(y.cfg, y.path, any_progress)
    state = yt_state(y.path)
    assert "status" not in state  # stopping is not a failure
    first, second, third = state["split"]["parts"]
    assert first["video_id"] == "v1" and second["session"]["sent"] > 0 and third == {}
    twrec.util.STOP.clear()
    y.on_put = None
    assert twrec.upload.process_job(y.cfg, y.path, any_progress)
    assert len(y.sessions) == 3  # part 1 was not uploaded again, part 2 carried on
    assert_exact(y)


def test_part_starts_over_if_ffmpeg_makes_other_bytes(split_yt, caplog):
    y = split_yt()
    y.drop = set(range(2, 50))  # part 1 fails for now
    twrec.upload.process_job(y.cfg, y.path, any_progress)
    job = load(y.path)
    job["targets"]["youtube"]["split"]["parts"][0]["session"]["sha"] = "0" * 64  # as if other bytes were sent
    twrec.util.write_json(y.path, job)
    y.drop = set()
    assert twrec.upload.process_job(y.cfg, y.path, any_progress, retry=True)
    assert "does not make the same bytes" in caplog.text
    assert len(y.sessions) == 4 and y.sessions[0]["id"] is None  # the first session was never finished
    assert_exact(y)


def test_part_that_fails_its_check_is_not_made_into_a_video(split_yt, monkeypatch):
    y = split_yt()

    def check(self, label):
        raise ValueError(f"part {label}: ffmpeg did not read past the part's end")

    monkeypatch.setattr(twrec.youtube.PartStream, "check", check)
    assert twrec.upload.process_job(y.cfg, y.path, any_progress)
    state = yt_state(y.path)
    assert state["status"] == "failed" and "was not made into a video" in state["error"]
    assert y.videos() == []  # the last bytes were never sent
    assert y.sessions[0]["total"] is None


def test_last_part_is_held_back_if_packets_are_missing(split_yt):
    y = split_yt()
    y.fail_from = 2  # stop after part 1
    twrec.upload.process_job(y.cfg, y.path, any_progress)
    job = load(y.path)
    split = job["targets"]["youtube"]["split"]
    assert split["parts"][0]["video_id"]
    split["totals"]["video"] += 1  # as if a packet of the original were in no part
    twrec.util.write_json(y.path, job)
    y.fail_from = None
    assert twrec.upload.process_job(y.cfg, y.path, any_progress, retry=True)
    state = yt_state(y.path)
    assert state["status"] == "failed" and "packets" in state["error"]
    assert len(y.videos()) == 2  # part 3 was not finished


def test_youtube_that_wants_the_size_first(split_yt, caplog):
    y = split_yt()
    y.reject_unknown = True
    assert twrec.upload.process_job(y.cfg, y.path, any_progress)
    state = yt_state(y.path)
    assert state["status"] == "failed" and state["split"]["known_size"]
    assert twrec.upload.process_job(y.cfg, y.path, any_progress, retry=True)
    vids = y.videos()
    assert all(s["total"] is not None for s in vids)
    assert_exact(y)


def test_split_starts_over_if_the_file_changed(split_yt):
    y = split_yt()
    y.fail_from = 2  # stop after part 1
    twrec.upload.process_job(y.cfg, y.path, any_progress)
    assert len(y.videos()) == 1
    job = load(y.path)
    job["targets"]["youtube"]["split"]["of"][1] += 1  # as if the file were another one now
    twrec.util.write_json(y.path, job)
    y.fail_from = None
    assert twrec.upload.process_job(y.cfg, y.path, any_progress, retry=True)
    assert len(y.videos()) == 4  # part 1 again, then 2 and 3


@needs_ffmpeg
def test_plan_split_cuts_just_before_keyframes(tmp_path):
    src = tmp_path / "v.mp4"
    make_video(src)
    info = twrec.youtube.source_info(src)
    assert info["totals"] == {"video": 600, "audio": 939}
    duration = twrec.youtube.media_duration(src)
    bounds = twrec.youtube.plan_split(src, info, duration, 3)
    assert [round(b, 3) for b in bounds] == [8.0, 14.0]
    assert all(b * 90000 % 1 != 0 for b in bounds)  # never right on a timestamp


@pytest.mark.parametrize("lengths, expected", [
    (["PT8S", "PT6S", "PT6S"], "ok"),
    (["PT8S", "PT6S", "PT1S"], ("problem", "YouTube: part 3/3 (c) is 00:00:01 long, but should be 00:00:06")),
])
def test_each_part_must_be_as_long_as_it_should(make_cfg, monkeypatch, lengths, expected):
    twrec.youtube._tokens.clear()
    cfg = make_cfg(ia=BOTH)
    cfg.yt_token_file.write_text(json.dumps({"refresh_token": "rt", "client_id": "cid"}))
    asked = []

    def request(method, url, params=None, **kw):
        asked.append(params)
        return resp(200, {"items": [{"id": vid, "status": {"uploadStatus": "processed"},
                                     "contentDetails": {"duration": d}} for vid, d in zip("abc", lengths)]})

    monkeypatch.setattr(requests, "post", lambda *a, **k: resp(200, {"access_token": "at"}))
    monkeypatch.setattr(requests, "request", request)
    info = {"video_id": "a", "videos": ["a", "b", "c"], "durations": [8.0, 6.0, 6.0]}
    assert twrec.youtube.verify(cfg, info) == expected
    assert asked == [{"part": "status,contentDetails", "id": "a,b,c"}]  # one request for all of them


@pytest.mark.parametrize("statuses, expected", [
    (["processed", "processed"], "ok"),
    (["processed", "uploaded"], "pending"),
    (["processed", "rejected"], ("problem", "YouTube: part 2/2 (b): rejected (duplicate)")),
    (["processed", None], ("problem", "YouTube: part 2/2 (b): no longer has the video (deleted?)")),
])
def test_every_part_is_verified(make_cfg, monkeypatch, statuses, expected):
    twrec.youtube._tokens.clear()
    cfg = make_cfg(ia=BOTH)
    cfg.yt_token_file.write_text(json.dumps({"refresh_token": "rt", "client_id": "cid"}))
    asked = []

    def request(method, url, params=None, **kw):
        asked.append(params["id"])
        return resp(200, {"items": [{"id": vid, "status": {"uploadStatus": st, "rejectionReason": "duplicate"}}
                                    for vid, st in zip("ab", statuses) if st]})

    monkeypatch.setattr(requests, "post", lambda *a, **k: resp(200, {"access_token": "at"}))
    monkeypatch.setattr(requests, "request", request)
    assert twrec.youtube.verify(cfg, {"video_id": "a", "videos": ["a", "b"]}) == expected
    assert asked == ["a,b"]


def test_video_metadata_of_a_part(make_cfg):
    cfg = make_cfg(ia='[youtube]\ntitle = "{title}"')
    job = {"login": "foo", "name": "Foo", "date": "2026-01-02", "stream_title": "x" * 200}
    body = twrec.youtube.video_body(cfg, job, (2, 3))
    assert body["snippet"]["title"] == "x" * 94 + " (2/3)"
    assert body["snippet"]["description"].endswith("\n\nPart 2 of 3")


def test_status_shows_the_part_being_uploaded(make_cfg, make_job, capsys, monkeypatch):
    cfg = make_cfg()
    make_job(cfg, status="uploading", identifier="item")
    state = {"pid": 1, "upload": {"phase": "uploading", "part": "1/2", "file": "rec_1.ts", "sent": 50,
                                  "total": 100, "target": "youtube", "identifier": "item"}}
    cfg.state_file.write_text(json.dumps(state))
    monkeypatch.setattr(twrec.cli, "watcher_pid", lambda cfg: 1)
    twrec.cli.cmd_status(SimpleNamespace(config=str(cfg.path)))
    assert "Uploading: rec_1.ts  50.0%  (50.0 B / ~100.0 B)  → YouTube (part 1/2)" in capsys.readouterr().out


def test_too_old_ffmpeg_blocks_until_it_is_updated(split_yt, monkeypatch):
    y = split_yt()
    monkeypatch.setattr(twrec.youtube, "_can_split", False)
    monkeypatch.setattr(twrec.youtube, "ffmpeg_version", lambda: "4.4.2")
    assert twrec.upload.process_job(y.cfg, y.path, any_progress)
    state = yt_state(y.path)
    assert state["status"] == "failed" and state["blocked"] and "FFmpeg 5.0 or later (installed: 4.4.2)" in state["error"]
    assert y.sessions == []  # nothing was uploaded
    monkeypatch.setattr(twrec.youtube, "_can_split", True)  # updated
    assert twrec.upload.process_job(y.cfg, y.path, any_progress, retry=True)
    assert_exact(y)


@needs_ffmpeg
def test_this_ffmpeg_can_split(monkeypatch):
    monkeypatch.setattr(twrec.youtube, "_can_split", None)
    assert twrec.youtube.ffmpeg_can_split()
