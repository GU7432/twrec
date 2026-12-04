"""Small helpers: atomic writes, file locks, reading files and formatting."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


def fsync_path(path: Path) -> None:
    """Flush a file's data, or a directory's entries (renames, deletions), to disk."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path: Path, data, sync: bool = True) -> None:
    """Replace path atomically; with sync, a power failure cannot leave it empty either."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    if sync:
        fsync_path(tmp)
    tmp.replace(path)


def write_text_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, "utf-8")
    tmp.replace(path)


def read_jsonl(path: Path, limit: int = 0) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text("utf-8").splitlines()[-limit:] if limit else \
            path.read_text("utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def fsize(p: str | Path) -> int:
    try:
        return Path(p).stat().st_size
    except OSError:
        return 0


def try_lock(path: Path, block: bool = False):
    """flock the file; return the fd on success, else None. Released automatically when the process exits,
    and any child process that was given the fd (pass_fds)."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if block else fcntl.LOCK_NB))
        return fd
    except BlockingIOError:
        os.close(fd)
        return None


def unlock(fd) -> None:
    if fd is not None:
        os.close(fd)


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def hms(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


class RateTracker:
    """Sliding-window byte rate estimator (bytes/sec) for hashing and upload progress."""

    def __init__(self, window: float = 10.0, step: float = 0.5):
        self.window, self.step = window, step
        self._samples: list[tuple[float, int]] = []

    def reset(self) -> None:
        self._samples.clear()

    def update(self, done: int, now: float | None = None) -> float | None:
        t = time.monotonic() if now is None else now
        if not self._samples or done < self._samples[-1][1]:
            self._samples = [(t, done)]
            return None
        if t - self._samples[-1][0] >= self.step:
            self._samples.append((t, done))
            while len(self._samples) > 2 and t - self._samples[1][0] >= self.window:
                self._samples.pop(0)
        dt = t - self._samples[0][0]
        delta = done - self._samples[0][1]
        return delta / dt if dt > 0 and delta > 0 else None


def parse_time(s: str) -> datetime:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)


class UploadError(RuntimeError):
    """An upload to a target failed. retry_at: when to try again, if the target knows better than the
    usual backoff (e.g. YouTube's daily quota resets at midnight Pacific time). blocked: retrying would
    not help as long as the target's settings stay as they are (see policy() of the target module); it
    is then only tried again once they change, or when the user retries it."""

    def __init__(self, message: str, retry_at: float | None = None, blocked: str | None = None):
        super().__init__(message)
        self.retry_at = retry_at
        self.blocked = blocked


# ───────────────────────── Stopping ─────────────────────────
# Set when `twrec run` is told to stop: long-running work (uploads, hashing, waits between retries)
# then gives up with Stopped, and the ffmpeg/ffprobe children are stopped. What was given up is picked
# up again on the next run, and does not count as a failure.

STOP = threading.Event()


class Stopped(Exception):
    """Work was given up because twrec is stopping."""


def check_stop() -> None:
    if STOP.is_set():
        raise Stopped


def pause(sec: float) -> None:
    """Sleep, but raise Stopped as soon as twrec is stopping."""
    if STOP.wait(sec):
        raise Stopped


_children: set = set()
_children_lock = threading.Lock()


class Child(subprocess.Popen):
    """A helper process (ffmpeg, ffprobe). It gets its own session like streamlink, so a Ctrl+C in the
    terminal only reaches twrec, which then stops it itself (stop_children), whoever sent the signal.
    Use it in a with block: if the block raises (e.g. Ctrl+C in a CLI command), the process is killed
    instead of being left running."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("start_new_session", True)
        super().__init__(*args, **kwargs)
        with _children_lock:
            _children.add(self)
        if STOP.is_set():
            self.terminate()

    def __exit__(self, exc_type, *rest):
        try:
            if exc_type is not None and self.poll() is None:
                self.kill()
            return super().__exit__(exc_type, *rest)
        finally:
            with _children_lock:
                _children.discard(self)


def run(cmd: list[str], capture_output: bool = False, text: bool = False, errors: str | None = None,
        **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run, with the process as a Child."""
    if capture_output:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with Child(cmd, text=text or errors is not None, errors=errors, **kwargs) as p:
        out, err = p.communicate()
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def stop_children(sig: int = signal.SIGTERM) -> list[str]:
    """Send sig to every running Child; returns their names (for the log)."""
    with _children_lock:
        children = list(_children)
    names = []
    for p in children:
        if p.poll() is None:
            try:
                p.send_signal(sig)
                names.append(Path(str(p.args[0])).name)
            except OSError:
                pass
    return names


def running_children() -> list[str]:
    with _children_lock:
        return [Path(str(p.args[0])).name for p in _children if p.poll() is None]
