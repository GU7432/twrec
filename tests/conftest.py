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
