"""Douyin rooms: channel names, reading room pages, picking the stream, and how a recording is started."""

import json
import sys
import time
from types import SimpleNamespace

import pytest
import requests
from conftest import flv_frames, load, make_flv
from test_flv import frames_of

import twrec.config
import twrec.flv
import twrec.douyin as dy
import twrec.jobs
import twrec.recorder

# ───────────────────────── A room page, as Douyin serves it ─────────────────────────

def push(text: str) -> str:
    return f"<script>self.__pace_f.push([1,{json.dumps(text)}])</script>"


def quality(name, res, vbitrate, url=None, audio_only=False):
    url = url or f"http://pull-flv.example/stream-1_{name}.flv?wsSecret=x" + ("&only_audio=1" if audio_only else "")
    return name, {"main": {"flv": url, "hls": url.replace(".flv", ".m3u8"),
                           "sdk_params": json.dumps({"resolution": res, "vbitrate": vbitrate, "VCodec": "h264"})}}


DEFAULT_QUALITIES = [
    quality("ao", "", 0, audio_only=True),
    quality("hd", "1280x720", 4000000),
    quality("origin", "1920x1080", 6112000),
    quality("ld", "853x480", 1000000),
    quality("uhd", "1920x1080", 6000000),
]


def page(status=2, qualities=None, finish_time=None, flv_pull_url=None, inline=False, title="听歌",
         nickname="7u", room=True) -> str:
    """A page with the room's state in one chunk, and its stream data in a "T" row of its own that the
    state refers to as "$13" (cut in two chunks, as Douyin does)."""
    qualities = DEFAULT_QUALITIES if qualities is None else qualities
    stream_data = json.dumps({"common": {"stream": "1"}, "data": dict(qualities)})
    r = {"status": status, "id_str": "7716685530183764790", "title": title, "owner": {"nickname": nickname},
         "stream_url": {"flv_pull_url": flv_pull_url or {"FULL_HD1": "http://pull-flv.example/stream-1_uhd.flv",
                                                         "HD1": "http://pull-flv.example/stream-1_hd.flv"},
                        "live_core_sdk_data": {"pull_data": {"stream_data": stream_data if inline else "$13"}}}}
    if finish_time is not None:
        r["finish_time"] = finish_time
    state = {"roomStore": {"roomInfo": {"room": r} if room else {}}, "streamStore": {}}
    rows = "5:" + json.dumps(["$", "div", None, {"state": state}]) + "\n"
    return ("<html>" + push("0:[\"$\",\"html\"]\n") + push(rows)
            + push(f"13:T{len(stream_data):x},") + push(stream_data) + push("\n14:null\n") + "</html>")


# ───────────────────────── Channel names ─────────────────────────

@pytest.mark.parametrize("given, key", [
    ("douyin:555976133980", "douyin-555976133980"),
    ("douyin-555976133980", "douyin-555976133980"),
    ("DouYin:555976133980", "douyin-555976133980"),
    ("https://live.douyin.com/555976133980", "douyin-555976133980"),
    ("live.douyin.com/555976133980/", "douyin-555976133980"),
    ("https://live.douyin.com/555976133980?enter_from_merge=web_live", "douyin-555976133980"),
    ("https://www.douyin.com/live/555976133980", "douyin-555976133980"),
    ("https://www.douyin.com/+555976133980", "douyin-555976133980"),
    ("foo", "foo"),
    ("https://www.twitch.tv/Foo_1/", "foo_1"),
    ("https://www.douyin.com/user/MS4wLjABAAAA", None),  # a user page is not a room
    ("https://live.douyin.com/", None),
])
def test_parse_login(given, key):
    assert twrec.config.parse_login(given) == key


def test_channels_file_takes_douyin_rooms(tmp_path):
    path = tmp_path / "channels.txt"
    path.write_text("foo\nhttps://live.douyin.com/123 no-youtube\ndouyin:123\n")
    assert twrec.config.read_channel_opts(path) == {"foo": frozenset(), "douyin-123": frozenset({"youtube"})}
    added, already, invalid = twrec.config.add_channels(path, ["douyin:456", "https://live.douyin.com/123"])
    assert (added, already, invalid) == (["douyin-456"], ["douyin-123"], [])
    assert twrec.config.remove_channels(path, ["https://live.douyin.com/456"]) == ["douyin-456"]


def test_platform_template_variable(make_cfg):
    job = {"login": "douyin-123", "date": "2026-01-01", "name": "7u"}
    assert twrec.config.name_vars(job)["platform"] == "Douyin"
    assert twrec.config.name_vars({**job, "login": "foo"})["platform"] == "Twitch"
    cfg = make_cfg("remux_mp4 = false\n[douyin]\nquality = \"Origin, uhd\"\nmin_height = 1080")
    assert cfg.douyin_quality == ["origin", "uhd"] and cfg.douyin_min_height == 1080
    assert cfg.yt_tags == ["{login}", "{platform}", "VOD"]


# ───────────────────────── Reading a room page ─────────────────────────

def names(room):
    return [c["name"] for c in room["candidates"]]


def test_live_room():
    room = dy.parse_page(page())
    assert room["id"] == "7716685530183764790"
    assert room["title"] == "听歌" and room["display_name"] == "7u"
    # Best first by resolution, then bitrate; audio only left out
    assert names(room) == ["origin", "uhd", "hd", "ld"]
    best = room["candidates"][0]
    assert best["height"] == 1080 and best["bitrate"] == 6112000
    assert best["url"].startswith("https://")


def test_stream_data_given_inline():
    assert names(dy.parse_page(page(inline=True))) == ["origin", "uhd", "hd", "ld"]


def test_portrait_streams_count_their_short_side():
    room = dy.parse_page(page(qualities=[quality("hd", "720x1280", 4000000), quality("uhd", "1080x1920", 6000000)]))
    assert [(c["name"], c["height"]) for c in room["candidates"]] == [("uhd", 1080), ("hd", 720)]


def test_without_stream_data_the_names_are_used():
    room = dy.parse_page(page(qualities=[]))
    assert names(room) == ["full_hd1", "hd1"]


@pytest.mark.parametrize("kwargs", [
    {"status": 4},                       # offline
    {"finish_time": 1796686091},         # ended: what is left is a replay
    {"room": False},                     # no such room
    {"qualities": [quality("origin", "1920x1080", 6000000,
                           url="http://pull.example/s.flv?rtm_expr_tag=reflow_room_info")],
     "flv_pull_url": {"FULL_HD1": "http://pull.example/s_uhd.flv?rtm_expr_tag=reflow_room_info"}},
])
def test_not_live(kwargs):
    assert dy.parse_page(page(**kwargs)) is None


def test_a_page_without_room_data_is_an_error():
    with pytest.raises(dy.PageError):
        dy.parse_page("<html>Please verify you are human</html>")


# ───────────────────────── Picking the stream ─────────────────────────

def cands(*specs):
    out = [{"name": n, "url": f"https://x/{n}.flv", "height": h, "bitrate": b, "codec": "h264"} for n, h, b in specs]
    return sorted(out, key=dy.rank, reverse=True)


def test_choose():
    c = cands(("hd", 720, 4000000), ("uhd", 1080, 6000000), ("md", 360, 800000))
    assert dy.choose(c, ["best"])["name"] == "uhd"
    assert dy.choose(c, ["worst"])["name"] == "md"
    assert dy.choose(c, ["origin", "hd", "best"])["name"] == "hd"
    assert dy.choose(c, ["origin"]) is None


@pytest.fixture
def pages(monkeypatch):
    """Serve the given pages, in turn, as the room pages; no waiting between them."""
    served = []

    def serve(*htmls):
        queue = list(htmls)

        def fetch(login):
            served.append(login)
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(item, Exception):
                raise item
            return item

        monkeypatch.setattr(dy, "fetch_page", fetch)
        return served

    monkeypatch.setattr(dy, "REQUEST_GAP", 0)
    return serve


SD_ONLY = [quality("hd", "1280x720", 4000000), quality("origin", "1280x720", 4000000)]


def test_pick_reads_more_pages_for_a_better_stream(pages):
    served = pages(page(), page())
    d = dy.Douyin(60, ["best"], 0)
    stream = dy.parse_page(page(qualities=SD_ONLY))  # what the live check saw: 720p only
    assert d.pick("douyin-1", stream)["name"] == "origin"
    assert dy.describe(d.pick("douyin-1", stream)) == "origin 1080p 6.1 Mbps h264"
    assert len(served) == 4  # better on the 2nd page, the same on the 3rd: done


def test_pick_reads_every_page_even_if_two_say_the_same(pages):
    served = pages(page(qualities=SD_ONLY), page())  # 720p on the 2nd page too, 1080p only on the 3rd
    d = dy.Douyin(60, ["best"], 0)
    best = d.pick("douyin-1", dy.parse_page(page(qualities=SD_ONLY)))
    assert dy.describe(best) == "origin 1080p 6.1 Mbps h264"
    assert len(served) == dy.PICK_PAGES - 1


def test_pick_stops_once_min_height_is_met(pages):
    served = pages(page())
    d = dy.Douyin(60, ["best"], 1080)
    assert d.pick("douyin-1", dy.parse_page(page()))["height"] == 1080
    assert served == []


def test_pick_records_what_there_is_below_min_height(pages, caplog):
    served = pages(page(qualities=SD_ONLY))
    d = dy.Douyin(60, ["best"], 1080)
    assert d.pick("douyin-1", dy.parse_page(page(qualities=SD_ONLY)))["height"] == 720
    assert len(served) == dy.PICK_PAGES - 1
    assert "below min_height 1080p" in caplog.text


def test_pick_without_a_matching_quality(pages):
    pages(page())
    d = dy.Douyin(60, ["blu-ray"], 0)
    with pytest.raises(LookupError, match="no stream matches"):
        d.pick("douyin-1", dy.parse_page(page()))


# ───────────────────────── Live checks ─────────────────────────

def test_check_reads_each_room_at_most_every_interval(pages, clock):
    served = pages(page(), page(status=4))
    d = dy.Douyin(60, ["best"], 0)
    first = d.check(["douyin-1"])
    assert first["douyin-1"]["title"] == "听歌" and first["douyin-1"]["game"] == ""
    clock.now += 30
    assert d.check(["douyin-1"]) == first and len(served) == 1
    assert d.check(["douyin-1"], force=True) == {"douyin-1": None}
    clock.now += 30
    assert d.check(["douyin-1"]) == {"douyin-1": None} and len(served) == 2
    d.expire("douyin-1")
    d.check(["douyin-1"])
    assert len(served) == 3


def test_check_leaves_out_rooms_that_fail(pages, caplog):
    pages(requests.ConnectionError("reset"), page())
    d = dy.Douyin(60, ["best"], 0)
    assert d.check(["douyin-1", "douyin-2"]) == {"douyin-2": d.last["douyin-2"]}
    assert "[douyin-1] Douyin live check failed: reset" in caplog.text


def test_check_without_a_nickname_names_the_room(pages):
    pages(page(nickname=""))
    assert dy.Douyin(60, ["best"], 0).check(["douyin-9"])["douyin-9"]["display_name"] == "9"


def test_watcher_checks_both_platforms(make_cfg, monkeypatch, pages):
    pages(page())
    cfg = make_cfg()
    cfg.channels_file.write_text("foo\ndouyin:1\n")
    w = twrec.recorder.Watcher(cfg, upload=False)
    monkeypatch.setattr(w.twitch, "check", lambda logins: {l: None for l in logins})
    started = []
    monkeypatch.setattr(twrec.recorder, "Session", lambda w, login, stream: started.append(login) or
                        type("S", (), {"start": lambda self: None})())
    w.check()
    assert w.live["foo"] is None and w.live["douyin-1"]["title"] == "听歌"
    assert started == ["douyin-1"]


def test_watcher_keeps_going_when_twitch_fails(make_cfg, monkeypatch, pages):
    pages(page())
    cfg = make_cfg()
    cfg.channels_file.write_text("foo\ndouyin:1\n")
    w = twrec.recorder.Watcher(cfg, upload=False)
    w.live = {"foo": {"title": "before"}}

    def fail(logins):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(w.twitch, "check", fail)
    started = []
    monkeypatch.setattr(twrec.recorder, "Session", lambda w, login, stream: started.append(login) or
                        type("S", (), {"start": lambda self: None})())
    w.check()
    assert w.live["foo"] == {"title": "before"}  # unknown: kept, but nothing is started for it
    assert started == ["douyin-1"]


# ───────────────────────── Recording ─────────────────────────

# A fake streamlink: writes feed<N>.flv (the Nth connection) to stdout, then ends, or with
# feed<N>.wait, waits for SIGINT first. Its arguments go to args<N>.json
FAKE_STREAMLINK = f"""#!{sys.executable}
import json, signal, sys, time
from pathlib import Path
here = Path(__file__).parent
n = len(list(here.glob("args*.json"))) + 1
(here / f"args{{n}}.json").write_text(json.dumps(sys.argv[1:]))
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
feed = here / f"feed{{n}}.flv"
if feed.exists():
    sys.stdout.buffer.write(feed.read_bytes())
    sys.stdout.buffer.flush()
    (here / f"feed{{n}}.sent").touch()  # all of it is in the pipe now
if (here / f"feed{{n}}.wait").exists():
    time.sleep(60)
"""


@pytest.fixture
def feeds(monkeypatch, tmp_path):
    """What each streamlink connection sends: feeds.add(data, wait=False). feeds.args(n): its arguments."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "streamlink"
    script.write_text(FAKE_STREAMLINK)
    script.chmod(0o755)
    monkeypatch.setattr(twrec.recorder, "streamlink_bin", lambda: str(script))
    added = []

    def add(data: bytes, wait: bool = False) -> None:
        added.append(data)
        (bin_dir / f"feed{len(added)}.flv").write_bytes(data)
        if wait:
            (bin_dir / f"feed{len(added)}.wait").touch()

    return SimpleNamespace(add=add, args=lambda n: json.loads((bin_dir / f"args{n}.json").read_text()),
                           sent=lambda n: (bin_dir / f"feed{n}.sent").exists(),
                           count=lambda: len(list(bin_dir.glob("args*.json"))))


def douyin_session(cfg, live):
    """A Session for douyin-1. live(): what a forced check of the room says (a stream or None)."""
    stream = {**dy.parse_page(page()), "game": "", "created_at": ""}
    calls = []

    class FakeDouyin:
        def check(self, logins, force=False):
            calls.append(("check", force))
            return {login: live() for login in logins}

        def pick(self, login, s):
            calls.append(("pick", login))
            return s["candidates"][0]

    w = SimpleNamespace(cfg=cfg, _rec_done=lambda s: None, twitch=SimpleNamespace(auth_token="t"), douyin=FakeDouyin())
    return twrec.recorder.Session(w, "douyin-1", stream), calls


def recorded(cfg) -> list[dict]:
    """The jobs of douyin-1, in part order, each with the frames of its file."""
    folder = cfg.output_dir / "douyin-1"
    jobs = [load(p) for p in folder.glob("*.job.json")]
    jobs.sort(key=lambda j: j["part"])
    for j in jobs:
        j["frames"] = frames_of((folder / j["file"]).read_bytes())
    return jobs


def test_a_douyin_recording_is_one_connection_cut_at_keyframes(make_cfg, feeds):
    cfg = make_cfg('remux_mp4 = false\nsegment = "4s"')
    frames = flv_frames(10)
    feeds.add(make_flv(frames))
    session, calls = douyin_session(cfg, live=lambda: None)
    session.run()
    assert feeds.count() == 1 and calls == [("pick", "douyin-1"), ("check", True)]
    args = feeds.args(1)
    assert "--stdout" in args and "--output" not in args
    assert "--stream-segmented-duration" not in args and "--twitch-api-header" not in args
    assert args[-2:] == [f"httpstream://{dy.parse_page(page())['candidates'][0]['url']}", "best"]
    assert f"Referer={dy.LIVE_URL}" in args
    jobs = recorded(cfg)
    assert [j["status"] for j in jobs] == ["ready"] * 3 and [j["part"] for j in jobs] == [1, 2, 3]
    assert [f for j in jobs for f in j["frames"]] == frames  # every frame once, in order
    assert [twrec.flv.timestamp(j["frames"][0]) for j in jobs] == [0, 4000, 8000]
    assert all(j["quality"] == "origin 1080p 6.1 Mbps h264" and j["name"] == "7u" for j in jobs)
    assert len({j["identifier"] for j in jobs}) == 1
    starts = [j["media_start"] for j in jobs]
    assert starts == sorted(starts)  # each file notes when its first data arrived
    assert session.ok and session.active == []


def test_a_short_last_file_is_kept(make_cfg, feeds):
    cfg = make_cfg('remux_mp4 = false\nsegment = "4s"')
    frames = flv_frames(4.08)  # the stream ends 2 frames after the cut: a file of a few KiB
    feeds.add(make_flv(frames))
    session, _ = douyin_session(cfg, live=lambda: None)
    session.run()
    jobs = recorded(cfg)
    assert len(jobs) == 2 and len(jobs[1]["frames"]) == 4  # 2 video, 2 audio
    assert [f for j in jobs for f in j["frames"]] == frames


def test_a_douyin_recording_connects_again_while_the_room_is_live(make_cfg, feeds):
    cfg = make_cfg("remux_mp4 = false")
    first, second = flv_frames(3), flv_frames(3, start=5000)
    feeds.add(make_flv(first))
    feeds.add(make_flv(second))
    answers = iter([True, False])
    session, calls = douyin_session(cfg, live=lambda: session.stream if next(answers) else None)
    session.run()
    assert feeds.count() == 2 and [c[0] for c in calls] == ["pick", "check", "pick", "check"]
    jobs = recorded(cfg)
    assert [j["frames"] for j in jobs] == [first, second] and [j["part"] for j in jobs] == [1, 2]
    assert session.ok


def test_a_douyin_room_that_sends_nothing_is_left_to_the_next_check(make_cfg, feeds, monkeypatch):
    monkeypatch.setattr(twrec.recorder, "RECONNECT_PAUSE", 0)
    cfg = make_cfg("remux_mp4 = false")
    session, calls = douyin_session(cfg, live=lambda: session.stream)
    session.run()
    assert feeds.count() == twrec.recorder.RECONNECT_TRIES
    assert not session.ok and recorded(cfg) == [] and session.active == []


def test_stopping_a_douyin_recording_keeps_what_it_has(make_cfg, feeds):
    cfg = make_cfg('remux_mp4 = false\nsegment = "4s"')
    frames = flv_frames(6)
    feeds.add(make_flv(frames), wait=True)
    session, calls = douyin_session(cfg, live=lambda: pytest.fail("must not check after a stop"))
    session.start()
    deadline = time.monotonic() + 10
    while not (feeds.sent(1) and session.finishers):  # streamlink sent everything, and the 1st file is done
        assert time.monotonic() < deadline, "the feed did not get through"
        time.sleep(0.01)
    session.stop()
    session.join(10)
    assert not session.is_alive() and session.ok and session.active == []
    jobs = recorded(cfg)
    assert [j["status"] for j in jobs] == ["ready", "ready"]
    assert [f for j in jobs for f in j["frames"]] == frames


def test_flv_recordings_are_remuxed(make_cfg):
    cfg = make_cfg("remux_mp4 = true")
    assert twrec.jobs.needs_remux(cfg, {"file": "douyin-1-2026-01-01.flv", "status": "ready"})
    assert twrec.jobs.needs_remux(cfg, {"file": "foo-2026-01-01.ts", "status": "ready"})
    assert not twrec.jobs.needs_remux(cfg, {"file": "foo-2026-01-01.mp4", "status": "ready"})
