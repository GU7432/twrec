import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

import twrec.config
import twrec.jobs
import twrec.util

MEDIA = b"v" * 100_000  # above the 64 KiB "too small, discard" limit


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """No test may reach the network or use real IA keys."""
    def blocked(*args, **kwargs):
        raise AssertionError("unexpected network request")

    monkeypatch.setattr(requests.Session, "request", blocked)
    twrec.util.STOP.clear()  # a test that stops twrec must not stop the next one
    monkeypatch.delenv("IA_ACCESS_KEY", raising=False)
    monkeypatch.delenv("IA_SECRET_KEY", raising=False)


@pytest.fixture
def make_cfg(tmp_path):
    def make(top: str = "remux_mp4 = false", ia: str = "") -> twrec.config.Config:
        path = tmp_path / "config.toml"
        path.write_text(f'{top}\n[ia]\naccess_key = "a"\nsecret_key = "s"\n{ia}\n', "utf-8")
        return twrec.config.Config(path)

    return make


@pytest.fixture
def make_job():
    """Create a finished-but-not-finalized recording (as an interrupted watcher leaves it)."""
    def make(cfg, name="rec_1", login="foo", **fields) -> Path:
        folder = cfg.output_dir / login
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.ts").write_bytes(MEDIA)
        path = folder / f"{name}.job.json"
        twrec.util.write_json(path, {"status": "recording", "login": login, "name": login.title(),
                                "date": "2026-01-02", "stream_id": "42", "stream_title": "Hello",
                                "file": f"{name}.ts", "attempts": 0, **fields})
        return path

    return make


@pytest.fixture
def clock(monkeypatch):
    """Controllable time.time(); sleeping just advances it."""
    c = SimpleNamespace(now=1_800_000_000.0, sleeps=[])

    def sleep(sec):
        c.sleeps.append(sec)
        c.now += sec

    monkeypatch.setattr(time, "time", lambda: c.now)
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(twrec.util, "pause", sleep)  # waits between retries, which a stop would cut short
    return c


def load(path: Path) -> dict:
    return json.loads(path.read_text("utf-8"))


def media_names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.suffix in twrec.jobs.MEDIA_SUFFIXES)


# ───────────────────────── FLV ─────────────────────────

FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00"


def flv_tag(kind: int, ts: int, data: bytes) -> bytes:
    head = (bytes([kind]) + len(data).to_bytes(3, "big") + (ts & 0xFFFFFF).to_bytes(3, "big")
            + bytes([ts >> 24 & 0xFF]) + b"\x00\x00\x00")
    return head + data + (11 + len(data)).to_bytes(4, "big")


def flv_frames(seconds: float, fps: int = 25, gop: int = 25, start: int = 0, frame_size: int = 2000,
               jump_at: int | None = None, jump: int = 0) -> list[bytes]:
    """Video and audio tags as a live FLV has them: a keyframe every gop frames, each frame its own bytes."""
    tags = []
    for i in range(int(seconds * fps)):
        ts = start + i * 1000 // fps + (jump if jump_at is not None and i >= jump_at else 0)
        key = i % gop == 0
        tags.append(flv_tag(9, ts, bytes([0x17 if key else 0x27, 1, 0, 0, 0]) + i.to_bytes(4, "big") * (frame_size // 4)))
        tags.append(flv_tag(8, ts, bytes([0xAF, 1]) + i.to_bytes(4, "big") * 5))
    return tags


FLV_META = flv_tag(18, 0, b"\x02\x00\x0aonMetaData\x08\x00\x00\x00\x00\x00\x00\x09")
FLV_VSEQ = flv_tag(9, 0, bytes([0x17, 0, 0, 0, 0]) + b"avcC-config")
FLV_ASEQ = flv_tag(8, 0, bytes([0xAF, 0, 0x12, 0x10]))


def make_flv(frames: list[bytes]) -> bytes:
    return FLV_HEADER + FLV_META + FLV_VSEQ + FLV_ASEQ + b"".join(frames)


def flv_tags(data: bytes) -> list[bytes]:
    """The tags of an FLV file (after its header)."""
    assert data[:3] == b"FLV"
    out, i = [], 13
    while i < len(data):
        size = int.from_bytes(data[i + 1:i + 4], "big")
        out.append(data[i:i + 11 + size + 4])
        i += 11 + size + 4
    assert i == len(data)
    return out
