"""Douyin rooms: channel names, reading room pages, picking the stream, and how a recording is started."""

import json
import sys

import pytest
import requests
from test_recording import segments  # noqa: F401  (fixture)

import twrec.config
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

def test_segment_records_the_picked_stream(make_cfg, monkeypatch, tmp_path):
    script = tmp_path / "streamlink"
    script.write_text(f"#!{sys.executable}\n")
    script.chmod(0o755)
    monkeypatch.setattr(twrec.recorder, "streamlink_bin", lambda: str(script))
    cfg = make_cfg()
    stream = {**dy.parse_page(page()), "game": "", "created_at": ""}
    source = stream["candidates"][0]
    seg = twrec.recorder.Segment(cfg, "douyin-1", stream, "twitch-token", 0, None, source)
    try:
        args = seg.proc.args
        assert seg.file.suffix == ".flv"
        assert args[-2:] == [f"httpstream://{source['url']}", "best"]
        assert "--twitch-api-header" not in args
        assert f"Referer={dy.LIVE_URL}" in args
        assert seg.job["quality"] == "origin 1080p 6.1 Mbps h264"
        assert seg.job["name"] == "7u" and seg.job["stream_id"] == "7716685530183764790"
    finally:
        assert seg.finish() is False  # the script wrote nothing


def test_flv_recordings_are_remuxed(make_cfg):
    cfg = make_cfg("remux_mp4 = true")
    assert twrec.jobs.needs_remux(cfg, {"file": "douyin-1-2026-01-01.flv", "status": "ready"})
    assert twrec.jobs.needs_remux(cfg, {"file": "foo-2026-01-01.ts", "status": "ready"})
    assert not twrec.jobs.needs_remux(cfg, {"file": "foo-2026-01-01.mp4", "status": "ready"})


def test_segment_rollover_reads_the_room_again(make_cfg, segments):  # noqa: F811 (the fixture)
    from types import SimpleNamespace
    cfg = make_cfg('remux_mp4 = false\nsegment = "1s"')
    stream = {**dy.parse_page(page()), "game": "", "created_at": ""}
    calls = []

    class FakeDouyin:
        def check(self, logins, force=False):
            calls.append(("check", force))
            if len([c for c in calls if c[0] == "check"]) == 2:
                session.stop()  # stop during the second rollover
            return {login: stream for login in logins}

        def pick(self, login, s):
            calls.append(("pick", login))
            return s["candidates"][sum(c[0] == "pick" for c in calls) - 1]  # origin, then uhd

    w = SimpleNamespace(cfg=cfg, _rec_done=lambda s: None, twitch=SimpleNamespace(auth_token="t"), douyin=FakeDouyin())
    session = twrec.recorder.Session(w, "douyin-1", stream)
    session.run()
    assert calls == [("pick", "douyin-1"), ("check", True), ("pick", "douyin-1"), ("check", True)]
    assert len(segments) == 2 and session.ok
    assert all(s.file.suffix == ".flv" and s.proc.args[-2].startswith("httpstream://https://") for s in segments)
    assert segments[0].source != segments[1].source  # each segment picks its stream afresh
