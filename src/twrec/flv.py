"""Cutting an FLV stream into files, without losing or repeating a frame.

Douyin sends one endless FLV over HTTP, which streamlink cannot cut (--stream-segmented-duration only
works for HLS and DASH). So a Douyin recording is one connection whose FLV goes through split(): every
tag is copied as it is, into exactly one file, and a new file starts right before a video keyframe.
Each file starts with the FLV header, then the latest metadata and the video and audio sequence headers
(the decoder settings, which are not frames), so that each one can be played and remuxed on its own.

An FLV is a 9-byte header, a 4-byte PreviousTagSize0, then tags: an 11-byte tag header (type, data
size, timestamp in ms with an extra high byte, stream id), the data, and the tag's size (4 bytes).
"""

from __future__ import annotations

HEADER_SIZE = 13      # file header + PreviousTagSize0
TAG_HEADER_SIZE = 11
AUDIO, VIDEO, SCRIPT = 8, 9, 18
AAC = 10
KEYFRAME, COMMAND_FRAME = 1, 5
VIDEO_SEQ_CODECS = (7, 12)  # AVC, and HEVC as Chinese CDNs (Douyin among them) put it in a classic FLV
MAX_GAP_MS = 10_000   # a larger step between two video frames is a timestamp jump, not playing time
RETRY_MS = 60_000     # if a new file could not be started, try again after this much video


def read_exact(src, n: int) -> bytes:
    """n bytes, or fewer only at the end of src."""
    buf = b""
    while len(buf) < n:
        chunk = src.read(n - len(buf))
        if not chunk:
            break
        buf += chunk
    return buf


def timestamp(tag: bytes) -> int:
    return int.from_bytes(tag[4:7], "big") | tag[7] << 24


def retime(tag: bytes, ts: int) -> bytes:
    return tag[:4] + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([ts >> 24 & 0xFF]) + tag[8:]


def video_info(data: bytes) -> tuple[int, bool]:
    """(frame type, whether it is a sequence header) of a video tag's data. Enhanced RTMP (bit 0x80 set)
    has the frame type in bits 4-6 and the packet type in bits 0-3, where 0 is a sequence start."""
    b0 = data[0]
    if b0 & 0x80:
        return b0 >> 4 & 7, b0 & 0x0F == 0
    return b0 >> 4, b0 & 0x0F in VIDEO_SEQ_CODECS and len(data) > 1 and data[1] == 0


def is_metadata(data: bytes) -> bool:
    return data[:13] == b"\x02\x00\x0aonMetaData"  # AMF0 string "onMetaData"


def split(src, out, segment_ms: int, rotate) -> None:
    """Copy the FLV stream src (a binary file) to out until src ends. Once a file holds segment_ms
    of video (0: never), rotate() is called at the next video keyframe: it returns the file to go on
    with, or None to keep writing to out. Only the time between video frames counts, so timestamp
    jumps (which live streams have) do not make files shorter or longer.
    Whatever is not FLV is copied as it is. A tag whose data was cut short at the end (the connection
    ended, or streamlink was stopped, mid-tag) is left out: half a frame cannot be decoded, and in an
    mp4 it breaks tools that read every frame, e.g. ffmpeg when it joins files."""
    head = read_exact(src, HEADER_SIZE)
    out.write(head)
    if len(head) < HEADER_SIZE or head[:3] != b"FLV":
        while chunk := src.read(1 << 16):
            out.write(chunk)
        return
    meta = vseq = aseq = None
    elapsed, last_ts = 0, None
    while True:
        th = read_exact(src, TAG_HEADER_SIZE)
        if len(th) < TAG_HEADER_SIZE:
            return
        size = int.from_bytes(th[1:4], "big")
        rest = read_exact(src, size + 4)
        tag = th + rest
        if len(rest) < size:
            return
        if len(rest) < size + 4:  # only the size at its end is missing: the tag itself is whole
            out.write(tag)
            return
        kind, data = th[0] & 0x1F, rest[:size]
        if kind == VIDEO and data:
            frame, seq = video_info(data)
            if seq:
                vseq = tag
            elif frame != COMMAND_FRAME:
                ts = timestamp(tag)
                if last_ts is not None and 0 < ts - last_ts <= MAX_GAP_MS:
                    elapsed += ts - last_ts  # the file so far lasts until this frame
                last_ts = ts
                if frame == KEYFRAME and segment_ms and elapsed >= segment_ms:
                    new = rotate()
                    if new is None:
                        elapsed = max(0, segment_ms - RETRY_MS)
                    else:
                        out, elapsed = new, 0
                        out.write(head)
                        if meta:  # at 0: ffmpeg reads script data at any other time as a subtitle stream
                            out.write(retime(meta, 0))
                        for t in (vseq, aseq):
                            if t:
                                out.write(retime(t, ts))
        elif kind == AUDIO and len(data) > 1 and data[0] >> 4 == AAC and data[1] == 0:
            aseq = tag
        elif kind == SCRIPT and is_metadata(data):
            meta = tag
        out.write(tag)
