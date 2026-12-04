"""Stopping `twrec run` from elsewhere (`twrec stop`), the q key in its terminal, and processes that an
earlier `twrec run` left behind."""

from __future__ import annotations

import atexit
import errno
import json
import os
import select
import signal
import sys
import termios
import threading
import time
import tty
from contextlib import contextmanager, suppress
from pathlib import Path

from .config import Config
from .jobs import watcher_pid
from .util import STOP, stop_children

# ───────────────────────── Finding `twrec run` ─────────────────────────


def lock_holders(path: Path) -> set[int] | None:
    """The PIDs holding a flock on path, from /proc/locks; None if that cannot be read (not Linux)."""
    try:
        ino = path.stat().st_ino
        lines = Path("/proc/locks").read_text().splitlines()
    except OSError:
        return None
    pids = set()
    for line in lines:
        tok = line.split()
        if "->" in tok or len(tok) < 6 or tok[1] != "FLOCK":
            continue  # "->": waiting for the lock, not holding it
        if tok[5].rsplit(":", 1)[-1] == str(ino):
            pids.add(int(tok[4]))
    return pids


def cmdline(pid: int) -> list[str]:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")[:-1]
    except OSError:
        return []


def is_watcher(cfg: Config, pid: int) -> bool:
    """Whether pid really is the `twrec run` of this config: so that a PID that has been reused by
    another process is never signalled."""
    holders = lock_holders(cfg.lock_file)
    if holders and pid not in holders:  # empty: e.g. another PID namespace, so only the command line counts
        return False
    args = cmdline(pid)
    return not args or any("twrec" in a for a in args)  # no /proc (not Linux): the lock file is all we have


def read_state(cfg: Config) -> dict:
    try:
        return json.loads(cfg.state_file.read_text())
    except (OSError, ValueError):
        return {}


def describe_stopping(st: dict) -> str:
    waiting = st.get("waiting") or []
    elapsed = int(time.time() - st.get("since", time.time()))
    phase = {"now": " (stopping now)", "kill": " (killing what is left)"}.get(st.get("phase"), "")
    return f"Waiting for {', '.join(waiting) or 'twrec to exit'} ({elapsed} s){phase}"


def stop_watcher(cfg: Config, now: bool = False) -> None:
    """`twrec stop`: ask the running `twrec run` to stop, then follow it until it is gone."""
    pid = watcher_pid(cfg)
    if not pid:
        print("twrec run is not running" + leftover_hint(cfg))
        return
    if pid == -1:
        sys.exit(f"twrec run is running, but its PID is not in {cfg.lock_file.name} (an older version?); "
                 "stop it in its terminal, or with kill")
    if not is_watcher(cfg, pid):
        sys.exit(f"PID {pid} does not look like the twrec run of {cfg.path}; not stopping it")
    state = read_state(cfg)
    already = state.get("pid") == pid and state.get("stopping")
    if now or not already:
        try:
            # SIGUSR1 requests "stop now" idempotently, without ever escalating to an immediate exit
            os.kill(pid, signal.SIGUSR1 if now else signal.SIGTERM)
        except ProcessLookupError:
            print("Stopped")
            return
    print(f"Stopping twrec run (pid {pid}){' now' if now else ''}; Ctrl+C here only stops watching it")
    shown, last = None, 0.0
    deadline = time.monotonic() + cfg.stop_timeout + 60
    try:
        while watcher_pid(cfg):
            stopping = read_state(cfg).get("stopping")
            # Whenever what it waits for changes, and every 5 s
            key = stopping and (tuple(stopping.get("waiting") or ()), stopping.get("phase"))
            now_m = time.monotonic()
            if stopping and (key != shown or now_m - last >= 5):
                print(f"  {describe_stopping(stopping)}")
                shown, last = key, now_m
            if now_m > deadline:
                sys.exit(f"twrec run is still running after {int(cfg.stop_timeout + 60)} s; "
                         f"try `twrec stop --now`, or `kill -9 {pid}` (recordings are then kept as they are)")
            time.sleep(0.5)
    except KeyboardInterrupt:
        sys.exit("\nNo longer watching; twrec run keeps stopping")
    print("Stopped")


# ───────────────────────── Leftovers ─────────────────────────


def ppid(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def _is_twrec_cmd(args: list[str]) -> bool:
    """Whether args is a running `twrec` CLI invocation (e.g. `twrec upload`, `twrec resolve`)."""
    if not args:
        return False
    if any(Path(a).name == "twrec" for a in args[:2]):
        return True
    return any(a == "-m" and b in ("twrec", "twrec.cli") for a, b in zip(args, args[1:]))


def leftover_processes(cfg: Config) -> list[dict]:
    """streamlink, ffmpeg and ffprobe processes working on a file in output_dir whose `twrec` is gone
    (e.g. it was killed with kill -9). Linux only; empty elsewhere."""
    outs = {os.path.abspath(cfg.output_dir) + os.sep, str(cfg.output_dir.resolve()) + os.sep}
    watcher = watcher_pid(cfg)
    found = []
    for d in Path("/proc").glob("[0-9]*"):
        pid = int(d.name)
        args = cmdline(pid)
        if not args or pid == os.getpid():
            continue
        names = [Path(a).name for a in args[:2]]
        kind = next((k for k in ("streamlink", "ffmpeg", "ffprobe") if k in names), None)
        files = [a for a in args if any(a.startswith(o) for o in outs)]
        if not kind or not files:
            continue
        parent = ppid(pid)
        if parent is not None:
            if watcher and watcher > 0 and (parent == watcher or ppid(parent) == watcher):
                continue  # belongs to the running twrec run (or a child of its streamlink)
            if _is_twrec_cmd(cmdline(parent)):
                continue  # belongs to another running twrec command (e.g. `twrec upload` / `twrec resolve`)
        found.append({"pid": pid, "kind": kind, "file": Path(files[0]).name})
    return found


def leftover_hint(cfg: Config) -> str:
    left = leftover_processes(cfg)
    if not left:
        return ""
    return "\n" + "\n".join(describe_leftover(p) for p in left) + "\nStop them with `twrec stop --leftovers`"


def describe_leftover(p: dict) -> str:
    what = "still recording" if p["kind"] == "streamlink" else "still working on"
    return f"  {p['kind']} (pid {p['pid']}) from an earlier twrec run is {what} {p['file']}"


def alive(pid: int) -> bool:
    """Whether pid is running (a zombie, which has exited and waits for its parent, is not)."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def stop_leftovers(cfg: Config) -> None:
    """Stop leftover processes the same way `twrec run` stops its own: SIGINT (streamlink closes its file
    first), up to stop_timeout to finish, SIGINT again, then SIGKILL. Their files are kept, and handled
    by the next `twrec run` as usual."""
    left = leftover_processes(cfg)
    if not left:
        print("No leftover streamlink/ffmpeg processes")
        return
    for p in left:
        print(describe_leftover(p))
    stages = [(signal.SIGINT, cfg.stop_timeout), (signal.SIGINT, 5), (signal.SIGKILL, 5)]
    for sig, wait in stages:
        pids = [p["pid"] for p in left if alive(p["pid"])]
        if not pids:
            break
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        print(f"Sent {signal.Signals(sig).name} to {', '.join(map(str, pids))}")
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and any(alive(p) for p in pids):
            time.sleep(0.2)
    still = [p["pid"] for p in left if alive(p["pid"])]
    if still:
        sys.exit(f"Still running: {', '.join(map(str, still))}")
    print("Stopped. Their files are kept; the next twrec run finishes and uploads them as usual")


# ───────────────────────── CLI signal handling ─────────────────────────


@contextmanager
def cli_stopping(on_stop=None):
    """Handle SIGINT and SIGTERM cleanly in CLI commands without deadlocking in a signal handler.
    First signal: call on_stop (or set STOP and SIGTERM Child processes).
    Second signal: SIGKILL any Child processes and exit at once."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    r_fd, w_fd = os.pipe()
    os.set_blocking(w_fd, False)
    stops = 0

    def on_sig(*_):
        with suppress(OSError):
            os.write(w_fd, b"\x01")

    def loop():
        nonlocal stops
        try:
            while True:
                try:
                    data = os.read(r_fd, 64)
                except OSError:
                    break
                if not data:
                    break
                for _ in data:
                    stops += 1
                    if stops == 1:
                        if on_stop:
                            on_stop()
                        else:
                            STOP.set()
                            stop_children(signal.SIGTERM)
                    else:
                        stop_children(signal.SIGKILL)
                        os.write(2, b"\nStopped\n")
                        os._exit(130)
        finally:
            with suppress(OSError):
                os.close(r_fd)

    t = threading.Thread(target=loop, daemon=True, name="cli-stopper")
    t.start()
    prev = {sig: signal.signal(sig, on_sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, h in prev.items():
            if h is not None:
                signal.signal(sig, h)
        with suppress(OSError):
            os.close(w_fd)
        t.join(timeout=1)


# ───────────────────────── The q key ─────────────────────────


class Keys:
    """Like ffmpeg: press q in the terminal of `twrec run` to stop it. Only while it runs in the
    foreground of a terminal: in the background (`&`, after Ctrl+Z and bg) the terminal is left alone,
    as reading from it would stop twrec. Ctrl+C keeps working as before."""

    def __init__(self, on_q):
        self.on_q = on_q
        self.fd = None
        self.saved = None
        self.done = threading.Event()
        self._lock = threading.Lock()

    def start(self) -> bool:
        try:
            if not sys.stdin.isatty():
                return False
            self.fd = sys.stdin.fileno()
            self.saved = termios.tcgetattr(self.fd)
        except (OSError, ValueError, termios.error):
            return False
        atexit.register(self.restore)
        threading.Thread(target=self._run, daemon=True, name="keys").start()
        return True

    def _foreground(self) -> bool:
        try:
            return os.tcgetpgrp(self.fd) == os.getpgrp()
        except OSError:
            return False

    def _run(self) -> None:
        while not self.done.is_set():
            try:
                if not self._foreground():
                    time.sleep(0.5)
                    continue
                with self._lock:
                    if self.done.is_set():
                        return
                    if termios.tcgetattr(self.fd)[3] & termios.ICANON:  # again after Ctrl+Z and fg
                        tty.setcbreak(self.fd, termios.TCSANOW)  # one key at a time, no echo; Ctrl+C still works
                ready, _, _ = select.select([self.fd], [], [], 0.5)
                if ready:
                    ch = os.read(self.fd, 1)
                    if not ch:  # EOF (e.g. pty closed while running under nohup)
                        return
                    if ch.lower() == b"q":
                        self.on_q()
            except (OSError, termios.error) as e:
                err = e.errno if isinstance(e, OSError) else (e.args[0] if e.args else None)
                if err in (errno.EIO, errno.EBADF):
                    return
                time.sleep(0.5)

    def restore(self) -> None:
        with self._lock:
            self.done.set()
            if self.saved is not None and self._foreground():
                try:
                    termios.tcsetattr(self.fd, termios.TCSANOW, self.saved)
                except (OSError, termios.error):
                    pass
