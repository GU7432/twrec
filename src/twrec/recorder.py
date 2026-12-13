"""Live detection, recording (via streamlink) and the watcher that runs everything."""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path

import requests

from . import douyin, flv, hooks, youtube
from .config import TARGET_LABELS, Config, read_channel_opts
from .jobs import finalize_job, job_identifier, list_jobs, lock_path, remux_only, reset_interrupted
from .stopping import Keys, describe_leftover, leftover_processes
from .upload import housekeeping, process_job, ready_targets
from .util import (STOP, RateTracker, Stopped, check_stop, fsize, hms, human, parse_time, running_children,
                   stop_children, try_lock, unlock, write_json)
from .web import announce_web_server, make_web_server, parse_listen

log = logging.getLogger("twrec")


# ───────────────────────── Twitch ─────────────────────────

CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # Twitch web client's public Client-ID (same as biliup)
GQL_URL = "https://gql.twitch.tv/gql"
GQL_BATCH = 30  # max operations per GQL batch request
STREAM_QUERY = (
    "query($login:String!){user(login:$login){login displayName "
    "stream{id title type createdAt game{name}}}}"
)


class Twitch:
    """Live checks via GQL; falls back to anonymous requests if auth_token is rejected (same as biliup)."""

    def __init__(self, auth_token: str | None):
        self.auth_token = auth_token

    def _post(self, ops: list) -> list:
        while True:
            check_stop()
            h = {"Client-ID": CLIENT_ID, "Content-Type": "text/plain;charset=UTF-8"}
            if self.auth_token:
                h["Authorization"] = f"OAuth {self.auth_token}"
            r = requests.post(GQL_URL, headers=h, data=json.dumps(ops), timeout=15)
            try:
                body = r.json()
            except ValueError:
                body = None
            unauthorized = r.status_code == 401 or (
                isinstance(body, dict) and body.get("error") == "Unauthorized"
            )
            if unauthorized and self.auth_token:
                log.warning("Twitch auth_token rejected; falling back to anonymous requests")
                self.auth_token = None
                continue
            r.raise_for_status()
            if not isinstance(body, list):
                raise RuntimeError(f"Unexpected Twitch GQL response: {str(body)[:200]}")
            return body

    def check(self, logins: list[str]) -> dict[str, dict | None]:
        """Return {login: stream info, or None if offline}."""
        result: dict[str, dict | None] = {}
        for i in range(0, len(logins), GQL_BATCH):
            check_stop()
            chunk = logins[i : i + GQL_BATCH]
            ops = [{"query": STREAM_QUERY, "variables": {"login": l}} for l in chunk]
            for login, resp in zip(chunk, self._post(ops)):
                user = ((resp or {}).get("data") or {}).get("user") or {}
                s = user.get("stream")
                if s and s.get("type") == "live":
                    result[login] = {
                        "id": s.get("id") or "0",
                        "title": s.get("title") or "",
                        "game": (s.get("game") or {}).get("name") or "",
                        "created_at": s.get("createdAt") or "",
                        "display_name": user.get("displayName") or login,
                    }
                else:
                    result[login] = None
        return result


# ───────────────────────── Recording ─────────────────────────
# items.json: {login: {identifier, date, last}} - the item each channel last recorded into and when
# it was last seen recording, so a recording shortly after a disconnect continues the same item.


def append_history(cfg: Config, rec: dict) -> None:
    try:
        with open(cfg.history_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as e:
        log.warning("Failed to write history.jsonl: %s", e)


def streamlink_bin() -> str:
    local = Path(sys.executable).parent / "streamlink"
    return str(local) if local.exists() else "streamlink"


_items_lock = threading.Lock()
RECONNECT_PAUSE = 5  # seconds between attempts that recorded nothing
RECONNECT_TRIES = 3  # a Douyin room whose stream cannot be recorded this many times in a row is left to the next check
START_POLL = 0.2  # how often a new file is checked for its first data (media_start)


def update_items(cfg: Config, fn=None) -> dict:
    with _items_lock:
        try:
            items = json.loads(cfg.items_file.read_text("utf-8"))
        except (OSError, ValueError):
            items = {}
        if fn:
            fn(items)
            write_json(cfg.items_file, items)
        return items


class Segment:
    """One streamlink process = one file. (Douyin: see Piece.)"""
    min_size = 64 * 1024  # a smaller file is what is left of a failed start, and is discarded

    def __init__(self, cfg: Config, login: str, stream: dict, token: str | None,
                 duration: int, item: dict | None = None, source: dict | None = None):
        """source: for a Douyin room, the stream to record (douyin.Douyin.pick)."""
        self.cfg, self.login, self.source = cfg, login, source
        now = datetime.now().astimezone(cfg.tz)
        folder = cfg.output_dir / login
        folder.mkdir(parents=True, exist_ok=True)
        stem = f"rec_{login}_{now:%Y%m%d_%H%M%S_%f}"
        self.file = folder / f"{stem}{'.flv' if source else '.ts'}"  # Douyin sends FLV, Twitch MPEG-TS
        self.job_path = folder / f"{stem}.job.json"
        self.log = None
        self.stopped = False
        self._stop_lock = threading.Lock()
        self.media_start: float | None = None  # when its first data was written (see _find_start)
        self._start_thread: threading.Thread | None = None
        self._start_done = threading.Event()
        self.changes: list[dict] = []  # title/category changes while it recorded (Session._note_changes)
        self.lock = try_lock(lock_path(self.job_path))
        try:
            self._start(now, stream, token, duration, item)
        except Exception:
            # No Segment to finish(), so clean up here: the lock would be held until twrec exits
            if self.log:
                with suppress(OSError):  # closing flushes, which fails again if the disk is full
                    self.log.close()
            for p in (self.job_path, self.job_path.with_name(self.job_path.name + ".tmp"),  # .tmp: write_json
                      lock_path(self.job_path)):
                with suppress(OSError):
                    p.unlink(missing_ok=True)
            unlock(self.lock)
            raise

    def _start(self, now: datetime, stream: dict, token: str | None, duration: int,
               item: dict | None) -> None:
        """Write the job and start streamlink."""
        self._write_job(now, stream, item)
        self._launch(now, token, duration)

    def _write_job(self, now: datetime, stream: dict, item: dict | None) -> None:
        cfg, login = self.cfg, self.login
        started = parse_time(stream["created_at"]) if stream["created_at"] else now
        self.job = {
            "status": "recording",
            "login": login,
            "name": stream["display_name"],
            "date": item["date"] if item else f"{started.astimezone(cfg.tz):%Y-%m-%d}",
            "stream_id": stream["id"],
            "stream_title": stream["title"],
            "game": stream.get("game", ""),
            "stream_started_at": stream.get("created_at") or "",
            "file": self.file.name,
            "recorded_at": now.isoformat(),
            "attempts": 0,
        }
        if item:
            self.job["item"] = item["identifier"]
        if self.source:
            self.job["quality"] = douyin.describe(self.source)
        write_json(self.job_path, self.job)

    def _launch(self, now: datetime, token: str | None, duration: int) -> None:
        cfg, login, folder = self.cfg, self.login, self.file.parent
        cmd = [streamlink_bin(), "--stream-segment-threads", "3", "--retry-open", "3",
               "--force", "--output", str(self.file)]
        if token:
            cmd += ["--twitch-api-header", f"Authorization=OAuth {token}"]
        if duration:
            cmd += ["--stream-segmented-duration", f"{duration}s"]
        cmd += cfg.streamlink_args
        cmd += [f"https://www.twitch.tv/{login}", cfg.quality]

        self.log = open(folder / "streamlink.log", "ab")
        self.log.write(f"\n=== {now.isoformat()} {self.file.name} ===\n".encode())
        self.log.flush()
        # Separate session: we forward Ctrl+C ourselves so streamlink can shut down cleanly.
        # It also inherits the lock: if twrec dies (kill -9, out of memory) it keeps recording, and
        # until it is done nothing may finalize, remux, upload or delete the file
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=self.log,
                                     stderr=subprocess.STDOUT, start_new_session=True,
                                     pass_fds=(self.lock,))
        self.started = time.time()
        self._watch_start()

    def _watch_start(self) -> None:
        self._start_thread = threading.Thread(target=self._find_start, daemon=True, name=f"start-{self.login}")
        self._start_thread.start()

    def _find_start(self) -> None:
        """Note when the file gets its first data: the wall-clock time of (about) its first frame, to line it
        up with other things that happened during the stream, such as the chat. streamlink only creates the
        file once it has data; the time it was started (self.started) is a few seconds earlier."""
        while True:
            done = self._start_done.wait(START_POLL)
            if fsize(self.file) > 0:
                self.media_start = time.time()
                self.job["media_start"] = self.media_start
                try:
                    write_json(self.job_path, self.job)
                except OSError as e:  # e.g. the disk is full: it is still saved when the file is finalized
                    log.warning("[%s] Failed to write %s: %s", self.login, self.job_path.name, e)
                return
            if done:
                return

    def running(self) -> bool:
        return self.proc.poll() is None

    def stop(self) -> None:
        """Ask streamlink to finish: one SIGINT, so that it can close its file and clean up. A second
        one would make it skip that, so only stopping now (Watcher._shutdown) sends another."""
        with self._stop_lock:
            if not self.stopped and self.running():
                self.stopped = True
                self.proc.send_signal(signal.SIGINT)

    def finish(self) -> bool:
        """Wait for the process to exit and finalize the file. Returns whether a valid file was produced."""
        self.proc.wait()
        self.log.close()
        return self._finalize()

    def _finalize(self) -> bool:
        try:
            if self._start_thread:
                self._start_done.set()
                self._start_thread.join()
            if self.changes:
                self.job["changes"] = self.changes
            size = self.file.stat().st_size if self.file.exists() else 0
            if size < self.min_size:
                log.warning("[%s] Segment ended but file is too small (%s), discarding; see %s", self.login,
                            human(size), self.cfg.output_dir / self.login / "streamlink.log")
                self.file.unlink(missing_ok=True)
                self.job_path.unlink(missing_ok=True)
                lock_path(self.job_path).unlink(missing_ok=True)
                return False
            finalize_job(self.cfg, self.job_path, self.job)
            append_history(self.cfg, {
                "end": time.time(), "start": self.started, "duration": time.time() - self.started,
                "media_start": self.job.get("media_start"),
                "login": self.login, "name": self.job.get("name"),
                "title": self.job.get("stream_title"), "game": self.job.get("game"),
                "stream_id": self.job.get("stream_id"),
                "stream_started_at": self.job.get("stream_started_at") or None,
                "changes": self.changes, "size": size, "file": self.job["file"],
                "identifier": self.job["identifier"], "part": self.job.get("part")})
            hooks.queue_item(self.cfg, self.job)
            log.info("[%s] File done: %s (%s, %s) -> item %s", self.login, self.job["file"],
                     human(size), hms(time.time() - self.started), self.job["identifier"])
            return True
        finally:
            unlock(self.lock)


class Piece(Segment):
    """One file of a Douyin recording: the part of its DouyinFeed between two cuts. twrec writes it
    (out), not streamlink; proc, stop() and running() are about the feed's streamlink, so that stopping
    works as for a Segment."""

    def __init__(self, cfg: Config, login: str, stream: dict, item: dict | None, feed: DouyinFeed,
                 first: bool = True):
        """first: the first file of its feed. The others start where the one before ended, so they
        are kept however small they are (a stream that ended right after a cut)."""
        self.feed = feed
        if not first:
            self.min_size = 1
        self.out = None
        self.closed = threading.Event()  # set once nothing more is written to it
        super().__init__(cfg, login, stream, None, 0, item, feed.source)

    def _launch(self, now: datetime, token: str | None, duration: int) -> None:
        self.out = open(self.file, "wb")
        self.started = time.time()
        self._watch_start()

    @property
    def proc(self) -> subprocess.Popen:
        return self.feed.proc

    def running(self) -> bool:
        return not self.closed.is_set()

    def stop(self) -> None:
        self.feed.stop()

    def close(self) -> None:
        """Called by the feed once the file is complete."""
        try:
            self.out.close()
        except OSError as e:  # e.g. the disk is full: the file has what could be written
            log.error("[%s] Failed to write %s: %s", self.login, self.file.name, e)
        self.closed.set()

    def finish(self) -> bool:
        self.closed.wait()
        return self._finalize()


class DouyinFeed:
    """One streamlink connection to a Douyin stream. streamlink cannot cut an FLV stream into files, so
    it writes to a pipe, and flv.split cuts it at keyframes into Pieces: every frame goes into exactly
    one file, and consecutive files follow each other without a gap."""

    def __init__(self, session: Session, stream: dict, source: dict):
        self.session, self.cfg, self.login = session, session.cfg, session.login
        self.stream, self.source = stream, source
        self._stop_lock = threading.Lock()
        self.stopped = False
        folder = self.cfg.output_dir / self.login
        folder.mkdir(parents=True, exist_ok=True)
        cmd = [streamlink_bin(), "--retry-open", "3", "--stdout"]
        # The stream's own URL, as picked: streamlink's Douyin plugin would pick by name, from fewer streams
        for k, v in douyin.HEADERS.items():
            cmd += ["--http-header", f"{k}={v}"]
        cmd += self.cfg.streamlink_args
        cmd += [f"httpstream://{source['url']}", "best"]
        self.log = open(folder / "streamlink.log", "ab")
        try:
            self.log.write(f"\n=== {datetime.now().astimezone(self.cfg.tz).isoformat()} "
                           f"{douyin.describe(source)} ===\n".encode())
            self.log.flush()
            # Separate session, as for a Segment. If twrec dies, streamlink stops at its next write
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=self.log, start_new_session=True)
        except Exception:
            self.log.close()
            raise
        try:
            first = session._new_piece(stream, self)
        except Exception:
            self.proc.kill()
            self.proc.wait()
            self.proc.stdout.close()
            self.log.close()
            raise
        self.thread = threading.Thread(target=self._read, args=(first,), daemon=True, name=f"flv-{self.login}")
        self.thread.start()

    def running(self) -> bool:
        return self.thread.is_alive()

    def stop(self) -> None:
        """One SIGINT, as Segment.stop: streamlink closes its output, which ends the last file."""
        with self._stop_lock:
            if not self.stopped and self.proc.poll() is None:
                self.stopped = True
                self.proc.send_signal(signal.SIGINT)

    def join(self) -> None:
        self.thread.join()

    def _read(self, piece: Piece) -> None:
        current = piece

        def rotate():
            nonlocal current
            try:
                new = self.session._new_piece(self.session._fresh(self.stream), self, first=False)
            except Exception:
                log.exception("[%s] Could not start the next file; %s goes on", self.login, current.file.name)
                return None
            self.session._hand_off(current)
            current = new
            return new.out

        try:
            flv.split(self.proc.stdout, current.out, self.cfg.segment * 1000, rotate)
        except Exception:  # e.g. the disk is full: stop, and keep what was written
            log.exception("[%s] Recording failed; stopping it", self.login)
            self.stop()
            with suppress(OSError):
                while self.proc.stdout.read(1 << 16):
                    pass
        finally:
            with suppress(OSError):
                self.proc.stdout.close()
            self.proc.wait()
            self.log.close()
            current.close()  # only now: once it is closed, streamlink is gone too


class Session(threading.Thread):
    """Continuous recording of one channel. When segmenting, the next segment is started when time is
    up, and the old one keeps recording for `overlap` more seconds before ending on its own.
    Douyin is different: one streamlink connection, cut into files by twrec (DouyinFeed)."""

    def __init__(self, watcher: Watcher, login: str, stream: dict):
        super().__init__(daemon=True, name=f"rec-{login}")
        self.w, self.cfg, self.login, self.stream = watcher, watcher.cfg, login, stream
        self.stop_ev = threading.Event()
        self.current: Segment | None = None
        self.active: list[Segment] = []
        self.finishers: list[threading.Thread] = []
        self.ok = False
        self.started = time.time()
        self.item: dict | None = None  # {identifier, date} shared by every file of this session
        self._seen = (stream.get("title", ""), stream.get("game", ""))  # for _note_changes
        prev = update_items(self.cfg).get(login)
        if prev and self.cfg.reconnect_window and time.time() - prev.get("last", 0) <= self.cfg.reconnect_window:
            self.item = {"identifier": prev["identifier"], "date": prev["date"]}
            log.info("[%s] Previous recording ended %s ago; continuing item %s", login,
                     hms(time.time() - prev["last"]), prev["identifier"])

    def _touch(self) -> None:
        """Record that this channel is still recording into self.item (for reconnect_window)."""
        if self.item:
            item = {**self.item, "last": time.time()}
            try:
                update_items(self.cfg, lambda d: d.__setitem__(self.login, item))
            except OSError as e:
                log.warning("Failed to write items.json: %s", e)

    def _new_segment(self, stream: dict) -> Segment:
        dur = self.cfg.segment + self.cfg.overlap if self.cfg.segment else 0
        seg = Segment(self.cfg, self.login, stream, self.w.twitch.auth_token, dur, self.item)
        self._add_file(seg)
        return seg

    def _new_piece(self, stream: dict, feed: DouyinFeed, first: bool = True) -> Piece:
        """The next file of a Douyin recording (called by its feed)."""
        piece = Piece(self.cfg, self.login, stream, self.item, feed, first)
        self._add_file(piece)
        return piece

    def _add_file(self, seg: Segment) -> None:
        self.active.append(seg)  # first of all: streamlink is running now, so _abort must know about it
        if self.stop_ev.is_set():  # stop arrived while streamlink was starting
            seg.stop()
        self.current = seg
        if self.item is None:
            self.item = {"identifier": job_identifier(self.cfg, seg.job), "date": seg.job["date"]}
        self._touch()

    def _fresh(self, stream: dict) -> dict:
        """The stream as the watcher last saw it (for the title of the next file), without a request:
        a Douyin feed calls this while it must keep reading."""
        fresh = (getattr(self.w, "live", None) or {}).get(self.login)
        return fresh if isinstance(fresh, dict) else stream

    def _hand_off(self, piece: Piece) -> None:
        """A Douyin file is complete: close it and finalize it in the background."""
        piece.close()
        t = threading.Thread(target=self._finish, args=(piece,), daemon=True)
        t.start()
        self.finishers.append(t)  # only once started: _abort joins these

    def _finish(self, seg: Segment) -> bool:
        try:
            done = seg.finish()
            self.ok |= done
            return done
        except Exception:
            log.exception("[%s] Failed to finalize file", self.login)
            return False
        finally:
            if seg in self.active:
                self.active.remove(seg)
            self._touch()

    def run(self) -> None:
        try:
            self._run()
        except Exception:
            log.exception("[%s] Recording error", self.login)
            self._abort()
        finally:
            self.w._rec_done(self)

    def _abort(self) -> None:
        """After an error: stop every streamlink of this session and finalize what it recorded. Otherwise
        they would keep recording unnoticed (next to the watcher's next attempt) and their jobs stay locked."""
        for s in list(self.active):
            s.stop()
        for t in self.finishers:
            t.join()
        for s in list(self.active):  # the ones no finisher took care of
            self._finish(s)

    def _wait(self, running, pause=None) -> None:
        """Wait while running() and not stopped, and keep items.json's time of this channel fresh.
        pause(1) waits for up to a second (default: for a stop)."""
        touched = time.time()
        while running() and not self.stop_ev.is_set():
            (pause or self.stop_ev.wait)(1)
            self._note_changes()
            if time.time() - touched >= 60:  # so a crash mid-recording still counts as recent
                self._touch()
                touched = time.time()

    def _note_changes(self) -> None:
        """Note in each file being recorded when the stream's title or category changed, as the watcher
        last saw them (so to within check_interval)."""
        s = self._fresh(self.stream)
        now = (s.get("title", ""), s.get("game", ""))
        if now == self._seen:
            return
        self._seen = now
        change = {"t": time.time(), "title": now[0], "game": now[1]}
        log.info("[%s] Now: %s%s", self.login, now[0], f" ({now[1]})" if now[1] else "")
        for seg in list(self.active):
            if seg.running():
                seg.changes.append(change)

    def _run_douyin(self) -> None:
        """One streamlink connection, cut into files as it goes (DouyinFeed). If the connection ends while
        the room is still live, connect again right away: the watcher would only notice at its next check."""
        stream, failures = self.stream, 0
        while True:
            source = self.w.douyin.pick(self.login, stream)
            log.info("[%s] Recording stream %s", self.login, douyin.describe(source))
            feed = DouyinFeed(self, stream, source)
            if self.stop_ev.is_set():
                feed.stop()
            self._wait(feed.running, feed.thread.join)  # a stop reaches the feed through its files
            if self.stop_ev.is_set():
                feed.stop()
            feed.join()
            last = self.current
            got = self._finish(last) if last in self.active else False
            if self.stop_ev.is_set():
                break
            failures = 0 if got else failures + 1
            if failures >= RECONNECT_TRIES:
                log.warning("[%s] %d connections in a row recorded nothing; leaving it to the next check",
                            self.login, failures)
                break
            try:
                fresh = self.w.douyin.check([self.login], force=True).get(self.login)
            except Exception as e:
                log.warning("[%s] Live check after the connection ended failed: %s", self.login, e)
                fresh = None
            if not fresh or self.stop_ev.is_set():
                break  # ended (or unknown: the watcher checks again)
            log.info("[%s] Connection ended while the room is still live; connecting again", self.login)
            stream = fresh
            if failures:
                self.stop_ev.wait(RECONNECT_PAUSE)
        for t in self.finishers:
            t.join()

    def _run(self) -> None:
        stream = self.stream
        if self.stop_ev.is_set():
            return
        log.info("[%s] Recording started: %s", self.login, stream["title"])
        if douyin.is_douyin(self.login):
            return self._run_douyin()
        seg = self._new_segment(stream)
        while True:
            deadline = seg.started + self.cfg.segment if self.cfg.segment else float("inf")
            self._wait(lambda: seg.running() and time.time() < deadline)
            if self.stop_ev.is_set() or not seg.running():
                break  # stopped, or stream ended/disconnected (the watcher re-checks and resumes recording)
            # Segment time is up: make sure the stream is still live, then start the next segment;
            # the old one records for another `overlap` seconds
            try:
                fresh = self.w.twitch.check([self.login]).get(self.login)
            except Exception as e:
                log.warning("[%s] Live check before new segment failed (%s); starting it anyway", self.login, e)
                fresh = stream
            if self.stop_ev.is_set() or not fresh:
                break
            if fresh["id"] != stream["id"]:
                log.info("[%s] New stream detected: %s", self.login, fresh["title"])
            stream = fresh
            old, seg = seg, self._new_segment(stream)
            t = threading.Thread(target=self._finish, args=(old,), daemon=True)
            t.start()
            self.finishers.append(t)  # only once started: _abort joins these
        if self.stop_ev.is_set():
            for s in list(self.active):
                s.stop()
        self._finish(seg)
        for t in self.finishers:
            t.join()

    def stop(self) -> None:
        self.stop_ev.set()
        for s in list(self.active):
            s.stop()


# ───────────────────────── Watcher ─────────────────────────


class Watcher:
    def __init__(self, cfg: Config, upload: bool, skip=()):
        self.cfg = cfg
        self.twitch = Twitch(cfg.auth_token)
        self.douyin = douyin.Douyin(cfg.douyin_interval, cfg.douyin_quality, cfg.douyin_min_height)
        # The run's own switches (run --no-upload / --no-<target>): files wait for what is off, as with
        # the config's master switch, instead of being finished without it
        self.run_targets = [t for t in cfg.targets if t not in skip]
        self.upload = upload and cfg.upload and bool(self.run_targets)
        self.target_warnings: dict = {}  # ready_targets logs each target's problem once
        self.stop_ev = threading.Event()
        self.wake_ev = threading.Event()
        self.recs: dict[str, Session] = {}
        self.cooldown: dict[str, float] = {}
        self.live: dict[str, dict | None] = {}
        self.upload_state: dict | None = None
        self.last_check = 0.0
        self.state_error = False
        self.lock = threading.Lock()
        self.stops = 0                  # stop requests so far: Ctrl+C, SIGTERM, SIGHUP, q, `twrec stop`
        self._stops_lock = threading.Lock()
        self._stop_w: int | None = None
        self.now_ev = threading.Event()  # the second one (or SIGUSR1): stop now
        self.activity: str | None = None  # the file the worker is busy with
        self.worker_thread: threading.Thread | None = None
        self.keys: Keys | None = None

    def _on_signal(self, sig=None, *_) -> None:
        """Signal handler (and Keys callback): only writes to a non-blocking pipe so it can never
        deadlock on a Python lock."""
        w = self._stop_w
        if w is not None:
            with suppress(OSError):
                os.write(w, b"N" if sig == signal.SIGUSR1 else b"S")

    def _stop_loop(self, r_fd: int) -> None:
        """Dispatch stop requests off the signal handler thread."""
        try:
            while True:
                try:
                    data = os.read(r_fd, 64)
                except OSError:
                    break
                if not data:
                    break
                for b in data:
                    self.request_stop(now=(b == ord("N")))
        finally:
            with suppress(OSError):
                os.close(r_fd)

    def request_stop(self, *_, now: bool = False) -> None:
        """The first request stops cleanly, the second (or now=True, from SIGUSR1) stops now
        (streamlink no longer gets to clean up), the third exits at once."""
        with self._stops_lock:
            if now:
                self.stops = max(self.stops, 2)
                STOP.set()
                self.stop_ev.set()
                self.now_ev.set()
            else:
                self.stops += 1
                if self.stops == 1:
                    STOP.set()
                    self.stop_ev.set()
                elif self.stops == 2:
                    STOP.set()
                    self.now_ev.set()
                else:
                    self._exit_at_once()
        self.wake_ev.set()

    def _exit_at_once(self) -> None:
        """Third stop request: kill every child and exit. The recordings stay on disk; the next run
        finalizes them (as after kill -9, but without leaving streamlink behind)."""
        for seg in self._segments():
            if seg.running():
                with suppress(OSError):
                    seg.proc.kill()
        stop_children(signal.SIGKILL)
        if self.keys:
            self.keys.restore()
        os.write(2, b"\nStopped at once; recordings are kept and finished on the next run\n")
        os._exit(130)

    def _segments(self) -> list[Segment]:
        with self.lock:
            recs = list(self.recs.values())
        return [seg for r in recs for seg in list(r.active)]

    def _rec_done(self, rec: Session) -> None:
        with self.lock:
            if self.recs.get(rec.login) is rec:
                del self.recs[rec.login]
            if not rec.ok:  # nothing recorded: cool down to avoid a restart loop
                self.cooldown[rec.login] = time.time() + 120
        self.douyin.expire(rec.login)
        self.wake_ev.set()  # re-check right away and resume recording if still live

    def check(self) -> None:
        """Twitch channels are checked in batches, Douyin rooms one by one (each at most every [douyin]
        check_interval). A channel that cannot be checked keeps its last state."""
        channels = self.cfg.channels()
        if not channels:
            self.live = {}
            return
        live: dict[str, dict | None] = {}
        dy = [l for l in channels if douyin.is_douyin(l)]
        tw = [l for l in channels if not douyin.is_douyin(l)]
        try:
            if tw:
                live.update(self.twitch.check(tw))
        except Stopped:
            return
        except Exception as e:
            log.warning("Live check failed: %s", e)
        try:
            if dy:
                live.update(self.douyin.check(dy))
        except Stopped:
            return
        # A channel that could not be checked keeps its last state, but nothing is started for it
        known = set(live)
        live = {l: live[l] if l in known else self.live.get(l) for l in channels}
        for login, stream in live.items():
            if login not in known:
                continue
            was = self.live.get(login)
            if stream and not was:
                log.info("[%s] Went live: %s", login, stream["title"])
            elif was and not stream:
                log.info("[%s] Went offline", login)
        self.live = live
        with self.lock:
            for login, stream in live.items():
                if not stream or login not in known or login in self.recs or self.stop_ev.is_set():
                    continue
                if time.time() < self.cooldown.get(login, 0):
                    continue
                try:  # one channel's problem must not keep the others from being recorded
                    rec = Session(self, login, stream)
                    rec.start()
                except Exception:
                    log.exception("[%s] Failed to start recording", login)
                    continue
                self.recs[login] = rec  # if it is done already, _rec_done is still waiting for self.lock

    def worker(self) -> None:
        """Remuxes finished recordings and, where uploads are on, uploads them."""
        try:
            self._work()
        except Stopped:
            pass  # twrec is stopping: what was given up is done again on the next run
        finally:
            self.activity = None
            self.upload_state = None

    def _work(self) -> None:
        tracker = RateTracker()

        def _start_state(job, size, phase, target=None):
            tracker.reset()
            self.upload_state = {
                "phase": phase, "file": job["file"], "sent": 0, "total": size,
                "target": target, "identifier": job["identifier"], "rate": None,
            }

        def on_hash(job, size):
            _start_state(job, size, "hashing", "ia")

        def on_start(job, size, target):  # not any earlier: finalizing and remuxing change the file name
            _start_state(job, size, "uploading", target)

        def progress(sent, total, phase=None, part=None):
            # phase/part: while a file too long for YouTube is cut into parts and each one uploaded
            st = self.upload_state
            if st is None:
                return
            if phase and (phase, part) != (st.get("phase"), st.get("part")):
                tracker.reset()
                st = {**st, "phase": phase, "part": part}
            self.upload_state = {**st, "sent": sent, "total": total, "rate": tracker.update(sent)}

        while not self.stop_ev.is_set():
            did = False
            try:
                upload_opts = read_channel_opts(self.cfg.channels_file)
                jobs = list_jobs(self.cfg)
                if self.upload:
                    ready_targets(self.cfg, self.target_warnings)  # logs which targets cannot upload yet
            except Exception:  # e.g. channels.txt is unreadable: do not guess which channels may be uploaded
                log.exception("Error while listing jobs; will retry")
                jobs = []
            for path, job in jobs:
                if self.stop_ev.is_set():
                    break
                if job.get("status") == "recording" and job.get("login") in self.recs:
                    continue
                self.activity = job.get("file") or path.name
                if not (self.upload and self.cfg.channel_targets(job.get("login"), upload_opts)):
                    # uploads off (for this channel or this run): only remux and keep the file locally;
                    # it uploads once uploads are re-enabled
                    try:
                        if job.get("status") in ("remuxing", "hashing", "uploading"):
                            reset_interrupted(path)
                        if self.cfg.remux_mp4:
                            did |= remux_only(self.cfg, path)
                    except Stopped:
                        raise
                    except Exception:
                        log.exception("Error while processing job %s", path.name)
                    continue
                try:
                    did |= process_job(self.cfg, path, progress, on_start=on_start, on_hash=on_hash,
                                       opts=upload_opts, only=self.run_targets)
                except Stopped:
                    raise
                except Exception:
                    log.exception("Error while processing job %s", path.name)
                finally:
                    self.upload_state = None
            self.activity = None
            if self.upload and not self.stop_ev.is_set():
                housekeeping(self.cfg)
            if self.cfg.item_done_hook and not self.stop_ev.is_set():
                with self.lock:
                    busy = {r.item["identifier"] for r in self.recs.values() if r.item}
                try:
                    did |= hooks.run_due(self.cfg, busy)
                except Stopped:
                    raise
                except Exception:
                    log.exception("Error while running the item_done hook")
            if not did:
                self.stop_ev.wait(20)

    def write_state(self, stopping: dict | None = None) -> None:
        with self.lock:
            recs = dict(self.recs)
        chans = {}
        for login in self.cfg.channels():
            s = self.live.get(login)
            r = recs.get(login)
            seg = r.current if r else None
            active = list(r.active) if r else []
            chans[login] = {
                "live": bool(s),
                "name": (s or {}).get("display_name", login),
                "title": (s or {}).get("title", ""),
                "game": (s or {}).get("game", ""),
                "live_since": (s or {}).get("created_at", ""),
                "recording": str(seg.file) if seg else None,
                "files": [str(x.file) for x in active],
                "rec_started": r.started if r else None,
                "seg_started": seg.started if seg else None,
                "segments": len(active),
            }
        write_json(self.cfg.state_file, {
            "pid": os.getpid(), "updated": time.time(), "last_check": self.last_check,
            "upload_enabled": self.upload, "targets": self.run_targets if self.upload else [],
            "channels": chans, "upload": self.upload_state,
            **({"stopping": stopping} if stopping else {}),
        }, sync=False)  # only for `twrec status`, and written every few seconds

    def _tick(self) -> None:
        """One round of the main loop. Nothing that fails here may stop the recordings."""
        if self.wake_ev.is_set() or time.time() - self.last_check >= self.cfg.check_interval:
            self.wake_ev.clear()
            self.last_check = time.time()
            try:
                self.check()
            except Exception:
                log.exception("Error while checking channels; will retry")
        try:
            self.write_state()
            self.state_error = False
        except Exception as e:  # e.g. the disk is full
            if not self.state_error:  # this is tried every few seconds, so only log it once
                log.warning("Failed to write state.json: %s; will keep trying", e)
            self.state_error = True

    def run(self, web: str | None = None, web_control: bool | None = None) -> None:
        cfg = self.cfg
        listen = parse_listen(web) if web else None
        cfg.output_dir.mkdir(parents=True, exist_ok=True)
        lock = try_lock(cfg.lock_file)
        if lock is None:
            sys.exit("Another `twrec run` is already running (see `twrec status`, or stop it with `twrec stop`)")
        os.ftruncate(lock, 0)
        os.write(lock, f"{os.getpid()}\n".encode())  # for `twrec stop` and `twrec status`
        r_fd, w_fd = os.pipe()
        os.set_blocking(w_fd, False)
        self._stop_w = w_fd
        stop_thread = threading.Thread(target=self._stop_loop, args=(r_fd,), daemon=True, name="stopper")
        stop_thread.start()
        prev_sigs = {}
        web_srv = None
        try:
            if listen:
                web_srv = make_web_server(cfg, *listen, control=web_control)
                announce_web_server(web_srv, *listen)
                threading.Thread(target=web_srv.serve_forever, daemon=True,
                                 name="web").start()
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGUSR1):  # SIGHUP: the terminal was closed
                if sig == signal.SIGHUP and signal.getsignal(sig) == signal.SIG_IGN:
                    continue  # started with nohup: keep running
                prev_sigs[sig] = signal.signal(sig, self._on_signal)
            seg = (f"segments every {hms(cfg.segment)}, {cfg.overlap}s overlap" if cfg.segment
                   else "no segmenting")
            log.info("Watching %d channels (checking every %ds, %s), uploading to: %s",
                     len(cfg.channels()), cfg.check_interval, seg,
                     ", ".join(TARGET_LABELS[t] for t in self.run_targets) if self.upload else "nowhere (uploads off)")
            for p in leftover_processes(cfg):
                log.warning("%s; twrec leaves that file alone until it is done. Stop it with `twrec stop --leftovers`",
                            describe_leftover(p).strip())
            if cfg.remux_mp4:
                for tool in ("ffmpeg", "ffprobe"):
                    if not shutil.which(tool):
                        log.warning("%s not found: recordings will need attention instead of being uploaded "
                                    "(install it, or set remux_mp4 = false)", tool)
            if self.upload and "youtube" in self.run_targets and cfg.yt_max_duration:
                for tool in ("ffprobe", "ffmpeg") if cfg.yt_too_long == "split" else ("ffprobe",):
                    if not shutil.which(tool):
                        log.warning("%s not found: files too long for YouTube cannot be %s", tool,
                                    "checked" if tool == "ffprobe" else "uploaded in parts")
                if cfg.yt_too_long == "split" and shutil.which("ffmpeg") and not youtube.ffmpeg_can_split():
                    log.warning("ffmpeg %s is too old to upload files too long for YouTube in parts (needs 5.0 or "
                                "later): they will wait until it is updated", youtube.ffmpeg_version())
            if self.upload or cfg.remux_mp4 or cfg.item_done_hook:
                self.worker_thread = threading.Thread(target=self.worker, daemon=True, name="worker")
                self.worker_thread.start()
            self.keys = Keys(self._on_signal)
            if self.keys.start():
                log.info("Press q to stop (or Ctrl+C)")
            while not self.stop_ev.is_set():
                self._tick()
                self.wake_ev.wait(5)  # wake immediately when a recording ends or a stop signal arrives
        finally:
            try:
                self._shutdown()
            finally:
                if web_srv is not None:
                    web_srv.shutdown()
                    web_srv.server_close()
                cfg.state_file.unlink(missing_ok=True)
                if self.keys:
                    self.keys.restore()
                for sig, prev in prev_sigs.items():
                    if prev is not None:
                        signal.signal(sig, prev)
                w, self._stop_w = self._stop_w, None
                if w is not None:
                    with suppress(OSError):
                        os.close(w)
                stop_thread.join(timeout=1)
                unlock(lock)

    def _waiting(self, recs: list[Session]) -> list[str]:
        """What stopping still waits for, for the log, `twrec stop` and the status page."""
        out = [f"recording {r.login}" for r in recs if r.is_alive()]
        if self.worker_thread and self.worker_thread.is_alive():
            if self.upload_state:
                what = {"hashing": "hashing", "preparing": "preparing"}.get(self.upload_state.get("phase"), "upload")
                out.append(f"{what} of {self.upload_state['file']}")
            elif self.activity:
                out.append(f"processing {self.activity}")
            else:
                out.append("upload worker")
        out += [f"{name} (child)" for name in running_children() if not self.activity]
        return out

    def _shutdown(self) -> None:
        """Stop cleanly, in a bounded time, and leave no streamlink, ffmpeg or ffprobe behind:
        1. Every streamlink gets SIGINT at once. It closes its output file right away, then cleans up
           (which can take it a minute or two). Uploads and hashing are given up, ffmpeg/ffprobe get SIGTERM.
        2. After stop_timeout, or on a second stop request: SIGINT again, which makes streamlink skip the
           cleanup, and SIGKILL for ffmpeg/ffprobe.
        3. 5 s later: SIGKILL for whatever is left.
        What was recorded is finalized as usual. Uploads and remuxes start again on the next run, and
        do not count as failures. A third stop request exits at once (see request_stop)."""
        cfg = self.cfg
        STOP.set()
        with self.lock:
            recs = list(self.recs.values())
        hint = " (press q or Ctrl+C again to stop now)" if self.keys and self.keys.saved else \
            " (stop again to stop now)"
        log.info("Stopping%s...", hint)
        for r in recs:
            r.stop()
        stop_children()
        wall_start = time.time()
        start = last_log = time.monotonic()
        phase, phase_at = "clean", start
        waiting = self._waiting(recs)
        while waiting:
            now = time.monotonic()
            elapsed = now - start
            active_segs = [seg for r in recs for seg in list(r.active) if seg.running()]
            # If stopping now right away (e.g. `twrec stop --now` or stop_timeout = 0), wait briefly
            # so streamlink handles the first SIGINT (closing its file) before the second one arrives
            # (and is not coalesced).
            grace = 0.3 if active_segs else 0.0
            want_now = self.now_ev.is_set() or elapsed >= cfg.stop_timeout
            if phase == "clean" and want_now and elapsed >= grace:
                phase, phase_at = "now", now
                log.warning("Stopping now (%s): %s", "asked to" if self.now_ev.is_set() else
                            f"still busy after {cfg.stop_timeout} s", ", ".join(waiting))
                for seg in active_segs:
                    seg.proc.send_signal(signal.SIGINT)  # a second SIGINT: streamlink skips its cleanup
                stop_children(signal.SIGKILL)
            elif phase == "now" and now - phase_at >= 5:
                phase, phase_at = "kill", now
                killed = [r.login for r in recs for seg in list(r.active) if seg.running()]
                for seg in (seg for r in recs for seg in list(r.active)):
                    if seg.running():
                        seg.proc.kill()
                if killed:
                    log.warning("Killed streamlink of %s; what it recorded is kept", ", ".join(killed))
            elif phase == "kill" and now - phase_at >= 10:
                log.error("Not waiting any longer for: %s", ", ".join(waiting))  # e.g. an upload stuck in a request
                break
            elif now - last_log >= 5:
                log.info("Waiting for %s (%d s)", ", ".join(waiting), elapsed)
                last_log = now
            try:
                self.write_state({"since": wall_start, "waiting": waiting, "phase": phase})
            except Exception:
                pass
            self.wake_ev.wait(0.1 if phase == "clean" and want_now else 0.5)
            self.wake_ev.clear()
            waiting = self._waiting(recs)
        log.info("Stopped in %d s. Files not yet uploaded will be uploaded on the next run.", time.monotonic() - start)
