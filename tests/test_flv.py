"""Cutting a Douyin FLV stream into files: every frame in exactly one file, each file playable on its own."""

import io
import json
import shutil
import subprocess

import pytest
from conftest import FLV_HEADER, FLV_META, FLV_VSEQ, FLV_ASEQ, flv_frames, flv_tag, flv_tags, make_flv

import twrec.flv as flv
import twrec.jobs


def split(data: bytes, segment_ms: int, refuse: int = 0) -> list[bytes]:
    """Split data; the first `refuse` calls of rotate() fail."""
    outs = [io.BytesIO()]
    calls = []

    def rotate():
        calls.append(1)
        if len(calls) <= refuse:
            return None
        outs.append(io.BytesIO())
        return outs[-1]

    flv.split(io.BytesIO(data), outs[0], segment_ms, rotate)
    return [o.getvalue() for o in outs]


def frames_of(piece: bytes) -> list[bytes]:
    return [t for t in flv_tags(piece) if t not in (FLV_META, FLV_VSEQ, FLV_ASEQ) and not is_header_tag(t)]


def is_header_tag(t: bytes) -> bool:
    data = t[11:-4]
    return t[0] == 18 or (t[0] in (8, 9) and data[1] == 0)


def test_without_segmenting_the_stream_is_copied_as_it_is():
    data = make_flv(flv_frames(5))
    assert split(data, 0) == [data]


def test_every_frame_goes_into_exactly_one_file_in_order():
    frames = flv_frames(10)
    pieces = split(make_flv(frames), 4000)
    assert len(pieces) == 3
    assert [f for p in pieces for f in frames_of(p)] == frames
    for p in pieces:
        first = frames_of(p)[0]
        assert first[0] == 9 and first[11] >> 4 == 1  # starts with a keyframe
    assert [flv.timestamp(frames_of(p)[0]) for p in pieces] == [0, 4000, 8000]


def test_each_file_starts_with_the_header_metadata_and_sequence_headers():
    pieces = split(make_flv(flv_frames(10)), 4000)
    for p in pieces[1:]:
        assert p.startswith(FLV_HEADER)
        tags = flv_tags(p)
        key_ts = flv.timestamp(frames_of(p)[0])
        assert tags[0] == FLV_META  # at 0, or ffmpeg takes it for a subtitle stream
        assert tags[1] == flv.retime(FLV_VSEQ, key_ts) and tags[2] == flv.retime(FLV_ASEQ, key_ts)
        assert frames_of(p)[0] == tags[3]


def test_the_latest_sequence_header_is_repeated():
    new_seq = flv_tag(9, 3000, bytes([0x17, 0, 0, 0, 0]) + b"new-config")
    frames = flv_frames(10)
    at = frames.index(next(f for f in frames if flv.timestamp(f) == 3000))
    pieces = split(make_flv(frames[:at] + [new_seq] + frames[at:]), 4000)
    assert flv_tags(pieces[1])[1] == flv.retime(new_seq, 4000)


def test_cuts_wait_for_a_keyframe():
    frames = flv_frames(10, gop=75)  # a keyframe every 3 s
    pieces = split(make_flv(frames), 4000)
    assert [flv.timestamp(frames_of(p)[0]) for p in pieces] == [0, 6000]
    assert [f for p in pieces for f in frames_of(p)] == frames


def test_timestamp_jumps_do_not_count_as_time():
    frames = flv_frames(10, jump_at=50, jump=3_600_000)  # an hour forward at 2 s
    pieces = split(make_flv(frames), 4000)
    assert len(pieces) == 3 and [f for p in pieces for f in frames_of(p)] == frames
    back = flv_frames(10, start=1_000_000, jump_at=50, jump=-900_000)
    assert len(split(make_flv(back), 4000)) == 3


def test_a_file_that_cannot_be_started_is_tried_again_later(monkeypatch):
    monkeypatch.setattr(flv, "RETRY_MS", 2000)
    frames = flv_frames(10)
    pieces = split(make_flv(frames), 4000, refuse=1)
    assert [flv.timestamp(frames_of(p)[0]) for p in pieces] == [0, 6000]
    assert [f for p in pieces for f in frames_of(p)] == frames


def test_what_is_not_flv_is_kept():
    assert split(b"not an flv at all" * 1000, 4000) == [b"not an flv at all" * 1000]
    data = make_flv(flv_frames(10))
    assert split(data[:5], 4000) == [data[:5]]


def test_a_tag_cut_short_at_the_end_is_left_out():
    frames = flv_frames(10)
    data = make_flv(frames)
    video, audio = frames[-2], frames[-1]  # the stream ends with a video tag, then an audio tag
    up_to_video = len(data) - len(audio) - len(video)
    up_to_audio = len(data) - len(audio)
    for cut_at, kept in [(up_to_video + 5, up_to_video),          # in the last video tag's header
                         (up_to_video + 11 + 100, up_to_video),   # in its data
                         (up_to_audio + 11 + 2, up_to_audio)]:    # in the last audio tag's data
        assert split(data[:cut_at], 0) == [data[:kept]]


def test_a_tag_missing_only_its_size_field_is_kept():
    data = make_flv(flv_frames(2))
    assert split(data[:-2], 0) == [data[:-2]]


def test_enhanced_rtmp_video():
    assert flv.video_info(bytes([0x90 | 1, 0, 0, 0])) == (1, False)  # keyframe, coded frames
    assert flv.video_info(bytes([0x90 | 0])) == (1, True)  # keyframe, sequence start
    assert flv.video_info(bytes([0x2C, 1])) == (2, False)  # HEVC the Chinese way: codec 12
    assert flv.video_info(bytes([0x1C, 0])) == (1, True)


needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")


@needs_ffmpeg
def test_real_flv_pieces_remux_and_together_have_every_packet(tmp_path):
    src = tmp_path / "live.flv"
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=25",
                    "-f", "lavfi", "-i", "sine", "-t", "9", "-c:v", "libx264", "-g", "25", "-c:a", "aac",
                    "-output_ts_offset", "1000", str(src)], check=True)  # a live stream does not start at 0
    pieces = split(src.read_bytes(), 3000)
    assert len(pieces) == 3
    total = twrec.jobs.count_packets(src)
    counts = []
    for i, data in enumerate(pieces):
        p = tmp_path / f"piece{i}.flv"
        p.write_bytes(data)
        mp4 = twrec.jobs.remux(p)  # checks that the mp4 has every packet of the piece
        counts.append(twrec.jobs.count_packets(p))
        probed = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json",
                                            str(mp4)], capture_output=True, text=True, check=True).stdout)
        assert sorted(s["codec_type"] for s in probed["streams"]) == ["audio", "video"]
    assert sum(counts, start=type(total)()) == total
