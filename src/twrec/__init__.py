"""twrec — watch Twitch channels, record live streams, and upload them to the Internet Archive.

Live detection follows biliup's approach (batched Twitch GQL queries). Recording is
delegated to streamlink (which has built-in Twitch ad filtering). Uploads go straight
to IA's S3-compatible API.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

log = logging.getLogger("twrec")

CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # Twitch web client's public Client-ID (same as biliup)
GQL_URL = "https://gql.twitch.tv/gql"
GQL_BATCH = 30  # max operations per GQL batch request
LOGIN_RE = re.compile(r"(?:twitch\.tv/)?([A-Za-z0-9_]{1,25})/?$")
STREAM_QUERY = (
    "query($login:String!){user(login:$login){login displayName "
    "stream{id title type createdAt game{name}}}}"
)
IA_S3 = "https://s3.us.archive.org"
IA_TASKS = "https://archive.org/services/tasks.php"
IA_META = "https://archive.org/metadata"
VERIFY_FIRST = 600     # first MD5 check against IA this long after upload (IA lists files once archived)
VERIFY_RETRY = 1800    # re-check interval while IA does not list the file yet

DEFAULT_CONFIG = """\
# twrec config (relative paths are resolved against this file's directory)

check_interval = 30          # how often to check who is live (seconds)
timezone = ""                # IANA time zone for {date} and file names, e.g. "Asia/Taipei"; empty = system local time
output_dir = "recordings"    # where recordings are stored
channels_file = "channels.txt"
quality = "best"             # streamlink quality, e.g. "best" / "1080p60,best"
segment = ""                 # segment length, e.g. "2h", "90m"; empty = no segmenting
segment_overlap = 15         # seconds consecutive segments overlap (next one starts early so nothing is lost)
reconnect_window = "30m"     # a recording starting within this long after the channel's previous one ended joins the
                             # same item and keeps its {date} (disconnects / restarts past midnight); 0 = off
remux_mp4 = true             # losslessly remux finished recordings to mp4 with ffmpeg, uploaded or not (requires ffmpeg)
streamlink_args = []         # extra streamlink arguments

[twitch]
auth_token = ""              # optional: auth-token cookie from your browser (sub/Turbo accounts skip ads)

[ia]
enabled = true
# Get keys at https://archive.org/account/s3.php
# or set the IA_ACCESS_KEY / IA_SECRET_KEY environment variables instead
access_key = ""
secret_key = ""
# Naming templates. Variables: {login} channel login, {name} display name,
#   {date} stream start date (local time), {stream_id}, {title} stream title at start
identifier = "{login}-{date}"            # same streamer + same day go into one item
filename = "{login}-{date}"              # -p1, -p2, ... appended when there are several files
title = "{login} VOD - {date}"
subject = ["VOD", "livestream", "{login}"]
mediatype = "movies"
collection = ""              # empty = unspecified, IA decides (like `ia upload` without a collection)
queue_derive = true          # let IA generate derivatives/previews; queued once per item after all files upload
derive_delay = 3600          # seconds to wait after the last upload before deriving (lets reconnect recordings join)
delete_after_upload = true   # delete local files once IA lists them with a matching MD5 and keep_hours has passed
keep_hours = 72              # hours to keep local files after upload before deleting (0 = as soon as verified)

[ia.extra_metadata]          # extra item metadata (optional; templates work here too)
# description = "Twitch stream recording of {name}"
"""

DURATION_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


def parse_duration(s) -> int:
    """'2h' / '90m' / '1h30m' / '45s' or a bare number (seconds) -> seconds; empty -> 0 (no segmenting)."""
    if not s:
        return 0
    if isinstance(s, (int, float)) or str(s).isdigit():
        return int(s)
    m = DURATION_RE.match(str(s).strip().lower())
    if not m or not any(m.groups()):
        sys.exit(f"Cannot parse segment length: {s!r} (e.g. 2h, 90m, 1h30m)")
    h, mi, se = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + se


# ───────────────────────── Config ─────────────────────────


class Config:
    def __init__(self, path: Path):
        self.path = path.resolve()
        self.base = self.path.parent
        if not self.path.exists():
            sys.exit(f"Config file {self.path} not found; run `twrec init` first")
        d = tomllib.loads(self.path.read_text("utf-8"))
        tw, ia = d.get("twitch", {}), d.get("ia", {})
        self.check_interval = max(10, int(d.get("check_interval", 30)))
        self.output_dir = self.base / d.get("output_dir", "recordings")
        self.channels_file = self.base / d.get("channels_file", "channels.txt")
        self.quality = d.get("quality", "best")
        self.segment = parse_duration(d.get("segment", ""))
        self.overlap = max(0, int(d.get("segment_overlap", 15)))
        self.reconnect_window = parse_duration(d.get("reconnect_window", "30m"))
        tz = str(d.get("timezone", "") or "").strip()
        try:
            self.tz = ZoneInfo(tz) if tz else None  # None = system local time
        except (ZoneInfoNotFoundError, ValueError):
            sys.exit(f"Unknown timezone: {tz!r} (use an IANA name such as Asia/Taipei)")
        self.remux_mp4 = bool(d.get("remux_mp4", True))
        self.streamlink_args = list(d.get("streamlink_args", []))
        self.auth_token = tw.get("auth_token", "") or None
        self.ia_enabled = bool(ia.get("enabled", True))
        self.ia_access = ia.get("access_key") or os.environ.get("IA_ACCESS_KEY", "")
        self.ia_secret = ia.get("secret_key") or os.environ.get("IA_SECRET_KEY", "")
        self.ia_identifier = ia.get("identifier", "{login}-{date}")
        self.ia_filename = ia.get("filename", "{login}-{date}")
        self.ia_title = ia.get("title", "{login} VOD - {date}")
        self.ia_subject = list(ia.get("subject", ["VOD", "livestream", "{login}"]))
        self.ia_mediatype = ia.get("mediatype", "movies")
        self.ia_collection = ia.get("collection", "")
        self.ia_derive = bool(ia.get("queue_derive", True))
        self.ia_derive_delay = max(0, int(ia.get("derive_delay", 3600)))
        self.derive_file = self.base / "derive.json"
        self.ia_delete = bool(ia.get("delete_after_upload", True))
        self.ia_keep_hours = max(0.0, float(ia.get("keep_hours", 72)))
        self.verify_file = self.base / "verify.json"
        self.ia_extra = dict(ia.get("extra_metadata", {}))
        self.state_file = self.base / "state.json"
        self.lock_file = self.base / ".twrec.lock"
        self.parts_file = self.base / "parts.json"
        self.items_file = self.base / "items.json"
        self.history_file = self.base / "history.jsonl"
        self._check_templates()

    def _check_templates(self) -> None:
        """Reject bad templates up front; otherwise they only fail once something is being recorded."""
        templates = [("identifier", self.ia_identifier), ("filename", self.ia_filename), ("title", self.ia_title)]
        templates += [("subject", x) for x in self.ia_subject]
        for k, val in self.ia_extra.items():
            templates += [(f"extra_metadata.{k}", x) for x in (val if isinstance(val, list) else [val])]
        # Optional values stay empty, as they can be in a real job
        sample = name_vars({"login": "login", "date": "2026-01-01"})
        for key, template in templates:
            try:
                str(template).format(**sample)
            except (LookupError, ValueError, AttributeError, TypeError) as e:
                sys.exit(f"Invalid template in {self.path}: [ia] {key} = {template!r} ({type(e).__name__}: {e}); "
                         f"available variables: {', '.join(f'{{{v}}}' for v in sample)}; "
                         "write {{ and }} for literal braces")

    def channels(self) -> list[str]:
        return read_channels(self.channels_file)

    def upload_on(self, login: str) -> bool:
        """Whether uploads are enabled for a channel (off if its channels.txt line has no-upload; unlisted channels count as on)."""
        return read_channel_opts(self.channels_file).get(login, True)


def parse_login(s: str) -> str | None:
    m = LOGIN_RE.search(s.strip())
    return m.group(1).lower() if m else None


NO_UPLOAD = "no-upload"  # per-line option in channels.txt: `<channel> no-upload` = record only, never upload


def parse_channel_line(line: str) -> tuple[str, bool] | None:
    """'login [no-upload]  # comment' -> (login, upload_enabled); None for blank/invalid lines."""
    tok = line.split("#", 1)[0].split()
    if not tok or not (login := parse_login(tok[0])):
        return None
    return login, NO_UPLOAD not in (t.lower() for t in tok[1:])


def read_channel_opts(path: Path) -> dict[str, bool]:
    """{login: upload_enabled}, in file order."""
    out: dict[str, bool] = {}
    if path.exists():
        for line in path.read_text("utf-8").splitlines():
            if (c := parse_channel_line(line)) and c[0] not in out:
                out[c[0]] = c[1]
    return out


def read_channels(path: Path) -> list[str]:
    return list(read_channel_opts(path))


def set_channel_upload(path: Path, logins: set[str], on: bool) -> list[str]:
    """Set or clear the no-upload flag for these channels in channels.txt, preserving comments and
    other lines. Returns the channels that actually changed."""
    if not path.exists():
        return []
    lines, changed = [], []
    for line in path.read_text("utf-8").splitlines():
        c = parse_channel_line(line)
        if c and c[0] in logins:
            body, sep, comment = line.partition("#")
            tok = [t for t in body.split() if t.lower() != NO_UPLOAD]
            if not on:
                tok.append(NO_UPLOAD)
            new = " ".join(tok) + (f"  {sep}{comment}" if sep else "")
            if c[1] != on:
                changed.append(c[0])
            line = new
        lines.append(line)
    write_text_atomic(path, "\n".join(lines) + "\n")
    return changed


# ───────────────────────── Twitch ─────────────────────────


class Twitch:
    """Live checks via GQL; falls back to anonymous requests if auth_token is rejected (same as biliup)."""

    def __init__(self, auth_token: str | None):
        self.auth_token = auth_token

    def _post(self, ops: list) -> list:
        while True:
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


# ───────────────────────── Utilities ─────────────────────────


def write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(path)


def write_text_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, "utf-8")
    tmp.replace(path)


def try_lock(path: Path, block: bool = False):
    """flock the file; return the fd on success, else None. Released automatically when the process exits."""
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


def parse_time(s: str) -> datetime:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)


def append_history(cfg: Config, rec: dict) -> None:
    try:
        with open(cfg.history_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as e:
        log.warning("Failed to write history.jsonl: %s", e)


def streamlink_bin() -> str:
    local = Path(sys.executable).parent / "streamlink"
    return str(local) if local.exists() else "streamlink"


def lock_path(job_path: Path) -> Path:
    return job_path.with_name(job_path.name + ".lock")


# ───────────────────────── Naming ─────────────────────────
# Each recorded segment has a <temp-name>.job.json sidecar that tracks its state:
#   recording -> ready -> (remuxing ->) ready -> uploading -> deleted after a successful upload;
#   remuxing also happens for channels/runs with uploads off, after which the job stays `ready`;
#   on failure it becomes `failed` and a retry is scheduled.
# Each sidecar has a .lock (flock) held by the process currently recording/uploading it;
# if that process dies, the lock is released automatically.
# Files are recorded under a temporary name and only get a part number and their final
# name once finished (and known to be valid), so part numbers never have gaps.


def name_vars(job: dict) -> dict:
    return {"login": job["login"], "name": job.get("name") or job["login"],
            "date": job["date"], "stream_id": job.get("stream_id", ""),
            "title": job.get("stream_title", "")}


def job_identifier(cfg: Config, job: dict) -> str:
    # "item" is set when a recording continues the channel's previous item (see reconnect_window);
    # "identifier" itself is only set by finalize_job, which marks the recording as finished
    return job.get("identifier") or job.get("item") or re.sub(
        r"[^A-Za-z0-9._-]", "_", cfg.ia_identifier.format(**name_vars(job)))[:100]


def job_media(job_path: Path, job: dict) -> Path:
    """The job's media file, also when finalize_job was interrupted between renaming it and updating the job."""
    media = job_path.parent / job.get("file", "")
    if "pending" in job and not media.exists():
        return job_path.parent / job["pending"]["file"]
    return media


MEDIA_SUFFIXES = (".ts", ".mp4", ".mkv", ".flv")


def free_path(want: Path, own: Path) -> Path:
    """`want`, or the same with _2, _3, ... if another recording (any file but `own`) already uses
    that name. All media suffixes count, since remuxing changes a recording's suffix.
    Hold .parts.lock until the file is in place, so nothing else can pick the same name."""
    path, n = want, 2
    while any(p != own and p.exists()
              for p in (path, *(path.with_name(path.stem + x) for x in MEDIA_SUFFIXES))):
        path = want.with_name(f"{want.stem}_{n}{want.suffix}")
        n += 1
    return path


def plan_finalize(cfg: Config, job: dict, suffix: str) -> dict:
    """Assign the item and part number; returns the fields finalize_job adds to the job."""
    # Expand every template before taking a part number: a bad one raises here, with nothing changed yet
    v = name_vars(job)
    ident = job_identifier(cfg, job)
    base = re.sub(r'[/\\\0]', "_", cfg.ia_filename.format(**v))
    meta = {
        "mediatype": cfg.ia_mediatype,
        "title": cfg.ia_title.format(**v),
        "creator": v["login"],
        "date": v["date"],
        "subject": [s.format(**v) for s in cfg.ia_subject],
    }
    if cfg.ia_collection:
        meta["collection"] = cfg.ia_collection
    for k, val in cfg.ia_extra.items():
        meta[k] = [str(x).format(**v) for x in val] if isinstance(val, list) else str(val).format(**v)

    plock = try_lock(cfg.base / ".parts.lock", block=True)
    try:
        parts = json.loads(cfg.parts_file.read_text()) if cfg.parts_file.exists() else {}
        part = parts.get(ident, 0) + 1
        parts[ident] = part
        write_json(cfg.parts_file, parts)
    finally:
        unlock(plock)
    # A lone file without segmenting gets no suffix; with segmenting, or from the 2nd file in an item on, append -pN
    stem = base if (part == 1 and not cfg.segment) else f"{base}-p{part}"
    return {"file": stem + suffix, "identifier": ident, "part": part, "metadata": meta}


def finalize_job(cfg: Config, job_path: Path, job: dict) -> None:
    """For a finished recording: assign the item and part number, rename the file, write metadata, mark it ready.

    The planned fields are saved as "pending" before the rename, so if this is interrupted at any
    point, calling it again carries on with the same part number instead of losing track of the file."""
    src = job_path.parent / job["file"]
    pending = job.get("pending") or plan_finalize(cfg, job, src.suffix)
    if src.exists():  # otherwise an interrupted run already renamed it
        plock = try_lock(cfg.base / ".parts.lock", block=True)
        try:
            # Taken if e.g. the filename template has no {date} and an older item has a file of this name
            dst = free_path(src.with_name(pending["file"]), src)
            job["pending"] = {**pending, "file": dst.name}
            write_json(job_path, job)
            src.rename(dst)
        finally:
            unlock(plock)
    job.update(status="ready", **job.pop("pending"))
    write_json(job_path, job)


# ───────────────────────── Recording ─────────────────────────
# items.json: {login: {identifier, date, last}} - the item each channel last recorded into and when
# it was last seen recording, so a recording shortly after a disconnect continues the same item.

_items_lock = threading.Lock()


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
    """One streamlink process = one file."""

    def __init__(self, cfg: Config, login: str, stream: dict, token: str | None,
                 duration: int, item: dict | None = None):
        self.cfg, self.login = cfg, login
        now = datetime.now().astimezone(cfg.tz)
        folder = cfg.output_dir / login
        folder.mkdir(parents=True, exist_ok=True)
        stem = f"rec_{login}_{now:%Y%m%d_%H%M%S_%f}"
        self.file = folder / f"{stem}.ts"
        self.job_path = folder / f"{stem}.job.json"
        self.lock = try_lock(lock_path(self.job_path))
        started = parse_time(stream["created_at"]) if stream["created_at"] else now
        self.job = {
            "status": "recording",
            "login": login,
            "name": stream["display_name"],
            "date": item["date"] if item else f"{started.astimezone(cfg.tz):%Y-%m-%d}",
            "stream_id": stream["id"],
            "stream_title": stream["title"],
            "game": stream.get("game", ""),
            "file": self.file.name,
            "recorded_at": now.isoformat(),
            "attempts": 0,
        }
        if item:
            self.job["item"] = item["identifier"]
        write_json(self.job_path, self.job)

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
        # Separate session: we forward Ctrl+C ourselves so streamlink can shut down cleanly
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=self.log,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        self.started = time.time()

    def running(self) -> bool:
        return self.proc.poll() is None

    def stop(self) -> None:
        if self.running():
            self.proc.send_signal(signal.SIGINT)

    def finish(self) -> bool:
        """Wait for the process to exit and finalize the file. Returns whether a valid file was produced."""
        self.proc.wait()
        self.log.close()
        try:
            size = self.file.stat().st_size if self.file.exists() else 0
            if size < 64 * 1024:
                log.warning("[%s] Segment ended but file is too small (%s), discarding; see %s", self.login,
                            human(size), self.cfg.output_dir / self.login / "streamlink.log")
                self.file.unlink(missing_ok=True)
                self.job_path.unlink(missing_ok=True)
                lock_path(self.job_path).unlink(missing_ok=True)
                return False
            finalize_job(self.cfg, self.job_path, self.job)
            append_history(self.cfg, {
                "end": time.time(), "start": self.started, "duration": time.time() - self.started,
                "login": self.login, "name": self.job.get("name"),
                "title": self.job.get("stream_title"), "game": self.job.get("game"),
                "stream_id": self.job.get("stream_id"), "size": size,
                "file": self.job["file"], "identifier": self.job["identifier"]})
            log.info("[%s] File done: %s (%s, %s) -> item %s", self.login, self.job["file"],
                     human(size), hms(time.time() - self.started), self.job["identifier"])
            return True
        finally:
            unlock(self.lock)


class Session(threading.Thread):
    """Continuous recording of one channel. When segmenting, the next segment is started when time is
    up, and the old one keeps recording for `overlap` more seconds before ending on its own."""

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
        self.active.append(seg)  # first of all: streamlink is running now, so _abort must know about it
        self.current = seg
        if self.item is None:
            self.item = {"identifier": job_identifier(self.cfg, seg.job), "date": seg.job["date"]}
        self._touch()
        return seg

    def _finish(self, seg: Segment) -> None:
        try:
            self.ok |= seg.finish()
        except Exception:
            log.exception("[%s] Failed to finalize file", self.login)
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

    def _run(self) -> None:
        stream = self.stream
        log.info("[%s] Recording started: %s", self.login, stream["title"])
        seg = self._new_segment(stream)
        while True:
            deadline = seg.started + self.cfg.segment if self.cfg.segment else float("inf")
            touched = time.time()
            while seg.running() and not self.stop_ev.is_set() and time.time() < deadline:
                self.stop_ev.wait(1)
                if time.time() - touched >= 60:  # so a crash mid-recording still counts as recent
                    self._touch()
                    touched = time.time()
            if self.stop_ev.is_set() or not seg.running():
                break  # stopped, or stream ended/disconnected (the watcher re-checks and resumes recording)
            # Segment time is up: make sure the stream is still live, then start the next segment;
            # the old one records for another `overlap` seconds
            try:
                fresh = self.w.twitch.check([self.login]).get(self.login)
            except Exception as e:
                log.warning("[%s] Live check before new segment failed (%s); starting it anyway", self.login, e)
                fresh = stream
            if not fresh:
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


# ───────────────────────── Upload ─────────────────────────


class _Reader:
    """File wrapper for requests: fixed Content-Length plus progress reporting."""

    def __init__(self, f, size: int, progress):
        self.f, self.size, self.sent, self.progress = f, size, 0, progress

    def __len__(self):
        return self.size

    def read(self, n=-1):
        chunk = self.f.read(n if n and n > 0 else 1 << 20)
        self.sent += len(chunk)
        self.progress(self.sent, self.size)
        return chunk


def ia_headers(cfg: Config, meta: dict, size: int) -> dict:
    h = {
        "authorization": f"LOW {cfg.ia_access}:{cfg.ia_secret}",
        "x-amz-auto-make-bucket": "1",
        "x-archive-size-hint": str(size),
        # Never derive per file, or each file's derive task blocks the archive task of the next one.
        # maybe_derive() queues a single derive once the whole item is uploaded (like `ia upload`
        # with multiple files, which only derives on the last one).
        "x-archive-queue-derive": "0",
        "Content-Length": str(size),
    }
    for key, value in meta.items():
        values = value if isinstance(value, list) else [value]
        for i, v in enumerate(values):
            name = f"x-archive-meta{i:02d}-{key}" if len(values) > 1 else f"x-archive-meta-{key}"
            h[name] = f"uri({quote(str(v), safe='')})"  # uri() lets non-ASCII values pass safely through headers
    return h


def file_md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        while chunk := f.read(8 << 20):
            h.update(chunk)
    return h.hexdigest()


def ia_upload(cfg: Config, identifier: str, media: Path, meta: dict, progress, md5: str) -> None:
    size = media.stat().st_size
    url = f"{IA_S3}/{identifier}/{quote(media.name)}"
    headers = ia_headers(cfg, meta, size)
    headers["Content-MD5"] = md5  # IA S3 rejects the upload if what it received does not match (as `ia upload --verify`)
    last = ""
    for attempt in range(6):
        try:
            with open(media, "rb") as f:
                r = requests.put(url, data=_Reader(f, size, progress), headers=headers, timeout=(30, 600))
            etag = r.headers.get("ETag", "").strip('"').lower()
            if r.status_code == 200 and re.fullmatch(r"[0-9a-f]{32}", etag) and etag != md5:
                last = f"MD5 mismatch: local {md5}, IA ETag {etag}"
            elif r.status_code == 200:
                return
            else:
                last = f"HTTP {r.status_code}: {r.text[:300]}"
                if r.status_code not in (429, 500, 502, 503, 504):
                    break  # auth/permission/bad-digest errors etc. — retrying right away will not help
        except requests.RequestException as e:
            last = repr(e)
        wait = 30 * (attempt + 1)
        log.warning("Upload of %s failed (%s), retrying in %ds", media.name, last, wait)
        time.sleep(wait)
    raise RuntimeError(last)


def _locked_json(cfg: Config, path: Path, update=None) -> dict:
    """Read (and optionally update in place) a small JSON dict shared between processes."""
    fd = try_lock(cfg.base / ".parts.lock", block=True)
    try:
        q = json.loads(path.read_text()) if path.exists() else {}
        if update:
            update(q)
            write_json(path, q)
        return q
    finally:
        unlock(fd)


def _derive_queue(cfg: Config, update=None) -> dict:
    """Read (and optionally update) the items awaiting derive: {identifier: last upload time}."""
    return _locked_json(cfg, cfg.derive_file, update)


def _verify_queue(cfg: Config, update=None) -> dict:
    """Uploaded files awaiting MD5 verification and/or local deletion: {local path: entry}."""
    return _locked_json(cfg, cfg.verify_file, update)


def ia_remote_md5(identifier: str, name: str) -> str | None:
    """The MD5 IA lists for a file; "" if IA does not list it yet; None if the lookup failed."""
    try:
        r = requests.get(f"{IA_META}/{identifier}/files", timeout=30)
        r.raise_for_status()
        files = r.json().get("result") or []
    except (requests.RequestException, ValueError, AttributeError) as e:
        log.warning("Failed to fetch file list of %s: %s; will retry", identifier, e)
        return None
    for f in files:
        if f.get("name") == name:
            return str(f.get("md5") or "").lower()
    return ""


def maybe_verify(cfg: Config, check_now: bool = False) -> None:
    """Compare each uploaded file's MD5 with what IA lists. Re-queue the upload on a mismatch;
    once verified, delete the local file after keep_hours (if delete_after_upload)."""
    now = time.time()
    for key, e in _verify_queue(cfg).items():
        media = Path(key)
        if not e.get("verified"):
            if not check_now and now < e.get("next_check", 0):
                continue
            remote = ia_remote_md5(e["identifier"], e["file"])
            if not remote:
                e["next_check"] = now + VERIFY_RETRY
                _verify_queue(cfg, lambda q: q.__setitem__(key, e))
                if remote == "" and now - e["uploaded"] > max(cfg.ia_keep_hours * 3600, 6 * 3600):
                    log.warning("IA still does not list %s/%s; keeping the local file",
                                e["identifier"], e["file"])
                continue
            if remote != e["md5"]:
                log.error("MD5 mismatch for %s/%s (local %s, IA %s)", e["identifier"], e["file"],
                          e["md5"], remote)
                job_path = Path(e["job_path"])
                if media.exists() and not job_path.exists():
                    write_json(job_path, {**e["job"], "status": "ready", "attempts": 0,
                                          "error": f"MD5 mismatch on IA ({remote}), re-uploading"})
                    log.info("Re-queued %s for upload", media.name)
                _verify_queue(cfg, lambda q: q.pop(key, None))
                continue
            log.info("Verified on IA (MD5 %s): %s/%s", remote, e["identifier"], e["file"])
            e["verified"] = True
            if not cfg.ia_delete:
                _verify_queue(cfg, lambda q: q.pop(key, None))
                continue
            _verify_queue(cfg, lambda q: q.__setitem__(key, e))
        if cfg.ia_delete and now >= e["uploaded"] + cfg.ia_keep_hours * 3600:
            media.unlink(missing_ok=True)
            log.info("Deleted local copy (verified, kept %g h): %s", cfg.ia_keep_hours, media.name)
            _verify_queue(cfg, lambda q: q.pop(key, None))


def queue_derive(cfg: Config, identifier: str) -> None:
    if cfg.ia_derive:
        _derive_queue(cfg, lambda q: q.__setitem__(identifier, time.time()))


def maybe_derive(cfg: Config, force: bool = False) -> None:
    """Queue a derive for each item that has no files still recording/pending upload and whose last
    upload was more than derive_delay ago."""
    q = _derive_queue(cfg)
    if not q:
        return
    busy = {job_identifier(cfg, j) for _, j in list_jobs(cfg)}
    for ident, last in q.items():
        if ident in busy or (not force and time.time() - last < cfg.ia_derive_delay):
            continue
        try:
            r = requests.post(IA_TASKS, json={"identifier": ident, "cmd": "derive.php"},
                              headers={"authorization": f"LOW {cfg.ia_access}:{cfg.ia_secret}"},
                              timeout=30)
            body = r.json() if r.content else {}
        except (requests.RequestException, ValueError) as e:
            log.warning("Failed to queue derive (%s): %s; will retry", ident, e)
            continue
        msg = str(body.get("error") or body.get("value") or "")
        if body.get("success") or "already" in msg.lower():
            log.info("Derive queued: https://archive.org/details/%s", ident)
            _derive_queue(cfg, lambda q: q.pop(ident, None) if q.get(ident) == last else None)
        else:
            log.warning("Failed to queue derive (%s): HTTP %s %s; will retry", ident, r.status_code,
                        msg or r.text[:200])


def remux_tmp(src: Path) -> Path:
    return src.with_name(src.stem + ".part.mp4")


def remux(src: Path) -> Path | None:
    """Remux src into remux_tmp(src) and return that, or None on failure. Leaves src alone."""
    if not shutil.which("ffmpeg"):
        log.warning("ffmpeg not found, skipping mp4 remux")
        return None
    tmp = remux_tmp(src)
    r = subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(src),
         "-map", "0", "-c", "copy", "-movflags", "+faststart", str(tmp)],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        log.warning("mp4 remux of %s failed, keeping the original .ts: %s", src.name, r.stderr.strip()[-300:])
        tmp.unlink(missing_ok=True)
        return None
    return tmp


def list_jobs(cfg: Config) -> list[tuple[Path, dict]]:
    out = []
    for p in sorted(cfg.output_dir.glob("*/*.job.json")):
        try:
            out.append((p, json.loads(p.read_text("utf-8"))))
        except (OSError, ValueError):
            pass
    return out


def needs_remux(cfg: Config, job: dict) -> bool:
    f = job.get("file", "")
    # remux_skipped: remux already failed (or ffmpeg was missing) for this file; don't retry in a loop
    return cfg.remux_mp4 and f.endswith(".ts") and job.get("remux_skipped") != f


def remux_job(cfg: Config, path: Path, job: dict, src: Path) -> Path:
    """Remux src and point the job at the mp4 (or mark the remux as skipped). Returns the job's media
    file; the original is left for prepare_job to delete.

    "remux_to" is saved just before the finished temporary file is renamed to it. So if it is set and
    the temporary file is gone, that rename was done and the mp4 is ours; any other existing mp4
    belongs to another recording and must not be overwritten."""
    status = job.get("status")
    if status == "remuxing":  # an earlier remux was interrupted
        status = "ready"
    dst = path.parent / job["remux_to"] if "remux_to" in job else None
    if dst is None or not dst.exists() or remux_tmp(src).exists():
        dst = None
        job.pop("remux_to", None)
        job["status"] = "remuxing"
        write_json(path, job)
        if tmp := remux(src):
            plock = try_lock(cfg.base / ".parts.lock", block=True)
            try:
                dst = free_path(src.with_suffix(".mp4"), src)
                job["remux_to"] = dst.name
                write_json(path, job)
                tmp.replace(dst)
            finally:
                unlock(plock)
    job.pop("remux_to", None)
    if dst:
        job.update(file=dst.name, remuxed_from=src.name)
    else:
        job["remux_skipped"] = src.name
    job["status"] = status
    write_json(path, job)
    return dst or src


def prepare_job(cfg: Config, path: Path, job: dict) -> Path | None:
    """With the job's lock held: finalize a leftover interrupted recording and remux it to mp4 if
    enabled. Returns the media file, or None if the job was removed."""
    media = job_media(path, job)
    if not media.exists():
        log.error("Job %s: file %s is missing, removing job", path.name, media.name)
        path.unlink()
        return None
    if "identifier" not in job:  # left over from a recording interrupted mid-way
        if media.stat().st_size < 64 * 1024:
            media.unlink()
            path.unlink()
            return None
        finalize_job(cfg, path, job)
        media = path.parent / job["file"]
    if needs_remux(cfg, job):
        media = remux_job(cfg, path, job, media)
    if "remuxed_from" in job:  # the job points at the mp4 now, so the original can go (also after an interruption)
        (path.parent / job["remuxed_from"]).unlink(missing_ok=True)
        del job["remuxed_from"]
        write_json(path, job)
    return media


def remux_only(cfg: Config, path: Path) -> bool:
    """Remux a finished recording without uploading it (uploads off). Returns True if anything was done."""
    lock = try_lock(lock_path(path))
    if lock is None:
        return False  # still recording, or another process is handling it
    try:
        if not path.exists():
            return False  # deleted (`twrec delete`) after it was listed
        job = json.loads(path.read_text("utf-8"))
        if "identifier" in job and "remuxed_from" not in job and not needs_remux(cfg, job):
            return False
        prepare_job(cfg, path, job)
        return True
    finally:
        unlock(lock)


def process_job(cfg: Config, path: Path, progress, retry: bool = False) -> bool:
    """Process a single job; with retry, a failed one is retried even if its next try is not due yet.
    Returns True if anything was attempted (success or failure)."""
    lock = try_lock(lock_path(path))
    if lock is None:
        return False  # still recording, or another process is uploading it
    try:
        if not path.exists():
            return False  # deleted (`twrec delete`) after it was listed
        job = json.loads(path.read_text("utf-8"))
        if not retry and job.get("status") == "failed" and time.time() < job.get("next_try", 0):
            return False
        media = prepare_job(cfg, path, job)
        if media is None:
            return True
        st = media.stat()
        if job.get("md5_of") != [media.name, st.st_size, st.st_mtime_ns]:
            job["md5"] = file_md5(media)
            job["md5_of"] = [media.name, st.st_size, st.st_mtime_ns]
        job["status"] = "uploading"
        write_json(path, job)
        log.info("Uploading %s -> https://archive.org/details/%s (%s, MD5 %s)",
                 media.name, job["identifier"], human(st.st_size), job["md5"])
        try:
            ia_upload(cfg, job["identifier"], media, job["metadata"], progress, job["md5"])
        except Exception as e:
            job["attempts"] = job.get("attempts", 0) + 1
            delay = min(6 * 3600, 300 * 2 ** (job["attempts"] - 1))
            job.update(status="failed", error=str(e), next_try=time.time() + delay)
            write_json(path, job)
            log.error("Upload of %s failed: %s (retrying in %d min)", media.name, e, delay // 60)
            return True
        log.info("Upload complete: https://archive.org/details/%s/%s", job["identifier"], media.name)
        queue_derive(cfg, job["identifier"])
        with open(cfg.base / "uploaded.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": datetime.now(timezone.utc).isoformat(),
                                "identifier": job["identifier"], "file": media.name,
                                "size": st.st_size, "md5": job["md5"]}, ensure_ascii=False) + "\n")
        entry = {"identifier": job["identifier"], "file": media.name, "md5": job["md5"],
                 "uploaded": time.time(), "next_check": time.time() + VERIFY_FIRST,
                 "job_path": str(path), "job": {k: v for k, v in job.items() if k != "error"}}
        _verify_queue(cfg, lambda q: q.__setitem__(str(media), entry))
        path.unlink()
        lock_path(path).unlink(missing_ok=True)
        return True
    finally:
        unlock(lock)


def ia_ready(cfg: Config) -> bool:
    if not cfg.ia_enabled:
        return False
    if not (cfg.ia_access and cfg.ia_secret):
        log.warning("IA keys not set (config or IA_ACCESS_KEY/IA_SECRET_KEY); uploads disabled")
        return False
    return True


# ───────────────────────── Watcher ─────────────────────────


class Watcher:
    def __init__(self, cfg: Config, upload: bool):
        self.cfg = cfg
        self.twitch = Twitch(cfg.auth_token)
        self.upload = upload and ia_ready(cfg)
        self.stop_ev = threading.Event()
        self.wake_ev = threading.Event()
        self.recs: dict[str, Session] = {}
        self.cooldown: dict[str, float] = {}
        self.live: dict[str, dict | None] = {}
        self.upload_state: dict | None = None
        self.last_check = 0.0
        self.lock = threading.Lock()

    def _rec_done(self, rec: Session) -> None:
        with self.lock:
            if self.recs.get(rec.login) is rec:
                del self.recs[rec.login]
            if not rec.ok:  # nothing recorded: cool down to avoid a restart loop
                self.cooldown[rec.login] = time.time() + 120
        self.wake_ev.set()  # re-check right away and resume recording if still live

    def check(self) -> None:
        channels = self.cfg.channels()
        if not channels:
            self.live = {}
            return
        try:
            live = self.twitch.check(channels)
        except Exception as e:
            log.warning("Live check failed: %s", e)
            return
        for login, stream in live.items():
            was = self.live.get(login)
            if stream and not was:
                log.info("[%s] Went live: %s", login, stream["title"])
            elif was and not stream:
                log.info("[%s] Went offline", login)
        self.live = live
        with self.lock:
            for login, stream in live.items():
                if not stream or login in self.recs or self.stop_ev.is_set():
                    continue
                if time.time() < self.cooldown.get(login, 0):
                    continue
                rec = Session(self, login, stream)
                self.recs[login] = rec
                rec.start()

    def worker(self) -> None:
        """Remuxes finished recordings and, where uploads are on, uploads them."""
        def progress(sent, total):
            if self.upload_state is not None:
                self.upload_state.update(sent=sent, total=total)

        while not self.stop_ev.is_set():
            did = False
            upload_opts = read_channel_opts(self.cfg.channels_file)
            for path, job in list_jobs(self.cfg):
                if self.stop_ev.is_set():
                    break
                if job.get("status") == "recording" and job.get("login") in self.recs:
                    continue
                if not (self.upload and upload_opts.get(job.get("login"), True)):
                    # uploads off (for this channel or this run): only remux and keep the file locally;
                    # it uploads once uploads are re-enabled
                    if self.cfg.remux_mp4:
                        try:
                            did |= remux_only(self.cfg, path)
                        except Exception:
                            log.exception("Error while remuxing job %s", path.name)
                    continue
                self.upload_state = {"file": job.get("file"), "sent": 0, "total": 0,
                                     "identifier": job.get("identifier")}
                try:
                    did |= process_job(self.cfg, path, progress)
                except Exception:
                    log.exception("Error while processing job %s", path.name)
                finally:
                    self.upload_state = None
            if self.upload:
                try:
                    maybe_derive(self.cfg)
                except Exception:
                    log.exception("Error while checking the derive queue")
                try:
                    maybe_verify(self.cfg)
                except Exception:
                    log.exception("Error while checking the verify queue")
            if not did:
                self.stop_ev.wait(20)

    def write_state(self) -> None:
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
            "upload_enabled": self.upload, "channels": chans, "upload": self.upload_state,
        })

    def run(self, web: str | None = None) -> None:
        cfg = self.cfg
        cfg.output_dir.mkdir(parents=True, exist_ok=True)
        lock = try_lock(cfg.lock_file)
        if lock is None:
            sys.exit("Another `twrec run` is already running (see `twrec status`)")
        if web:
            host, port = parse_listen(web)
            threading.Thread(target=serve_web, args=(cfg, host, port), daemon=True,
                             name="web").start()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: (self.stop_ev.set(), self.wake_ev.set()))
        seg = (f"segments every {hms(cfg.segment)}, {cfg.overlap}s overlap" if cfg.segment
               else "no segmenting")
        log.info("Watching %d channels (checking every %ds, %s), IA upload: %s",
                 len(cfg.channels()), cfg.check_interval, seg, "on" if self.upload else "off")
        if self.upload or cfg.remux_mp4:
            threading.Thread(target=self.worker, daemon=True, name="worker").start()
        try:
            while not self.stop_ev.is_set():
                if self.wake_ev.is_set() or time.time() - self.last_check >= cfg.check_interval:
                    self.wake_ev.clear()
                    self.last_check = time.time()
                    self.check()
                self.write_state()
                self.wake_ev.wait(5)  # wake immediately when a recording ends or a stop signal arrives
        finally:
            log.info("Stopping, waiting for recordings to finish...")
            with self.lock:
                recs = list(self.recs.values())
            for r in recs:
                r.stop()
            for r in recs:
                r.join(timeout=60)
            cfg.state_file.unlink(missing_ok=True)
            unlock(lock)
            log.info("Stopped. Files not yet uploaded will be uploaded on the next run.")


# ───────────────────────── Status page ─────────────────────────
# Read-only: only reads state.json / verify.json / derive.json / job sidecars / history.jsonl /
# uploaded.jsonl and file sizes; never touches recordings and never serves their contents. Listens on 127.0.0.1 by default; to expose it, use a tunnel such as
# `tailscale serve` instead of opening a port.

NET_SKIP = ("lo", "tailscale", "docker", "veth", "br-", "virbr", "wg")


def net_bytes() -> list[int] | None:
    """Total rx/tx bytes across physical NICs (from /proc/net/dev, excluding lo and virtual interfaces)."""
    try:
        lines = Path("/proc/net/dev").read_text().splitlines()[2:]
    except OSError:
        return None
    rx = tx = 0
    for line in lines:
        name, _, data = line.partition(":")
        if name.strip().startswith(NET_SKIP):
            continue
        f = data.split()
        rx, tx = rx + int(f[0]), tx + int(f[8])
    return [rx, tx]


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


def web_snapshot(cfg: Config) -> dict:
    now = time.time()
    pid = watcher_pid(cfg)
    state = {}
    if pid:
        try:
            state = json.loads(cfg.state_file.read_text())
        except (OSError, ValueError):
            pass
    opts = read_channel_opts(cfg.channels_file)
    chans = []
    for login, c in (state.get("channels") or {l: {} for l in opts}).items():
        files = c.get("files") or ([c["recording"]] if c.get("recording") else [])
        live_since = parse_time(c["live_since"]).timestamp() if c.get("live_since") else None
        chans.append({
            "login": login, "name": c.get("name") or login, "live": bool(c.get("live")),
            "upload": opts.get(login, True),
            "title": c.get("title", ""), "game": c.get("game", ""),
            "recording": bool(files), "segments": len(files),
            "bytes": sum(fsize(f) for f in files),
            "seg_bytes": fsize(c["recording"]) if c.get("recording") else 0,
            "rec_elapsed": now - c["rec_started"] if c.get("rec_started") else None,
            "seg_elapsed": now - c["seg_started"] if c.get("seg_started") else None,
            "live_elapsed": now - live_since if live_since else None,
        })
    jobs = list_jobs(cfg)
    job_status = {Path(j.get("file", "")).stem: j for _, j in jobs}
    uploaded = {(u.get("identifier"), Path(u.get("file", "")).stem): u
                for u in read_jsonl(cfg.base / "uploaded.jsonl")}
    history = []
    for h in reversed(read_jsonl(cfg.history_file, 200)):
        stem = Path(h.get("file", "")).stem
        j = job_status.get(stem)
        if (h.get("identifier"), stem) in uploaded:
            h["upload"] = "uploaded"
        elif j:
            h["upload"] = j.get("status") if opts.get(j.get("login"), True) else "held"
            h["error"] = str(j.get("error", ""))[:200] if j.get("status") == "failed" else ""
        else:
            h["upload"] = ""
        history.append(h)
    up = state.get("upload")
    if up and not pid:
        up = None
    try:
        du = shutil.disk_usage(cfg.output_dir if cfg.output_dir.exists() else cfg.base)
        disk = {"free": du.free, "total": du.total}
    except OSError:
        disk = None
    return {
        "now": now, "running": bool(pid), "pid": pid,
        "last_check_ago": now - state["last_check"] if state.get("last_check") else None,
        "upload_enabled": state.get("upload_enabled"), "channels": chans,
        "upload": up, "net": net_bytes(), "disk": disk,
        "queue": [{"file": j.get("file"), "status": j.get("status"),
                   "identifier": j.get("identifier"), "attempts": j.get("attempts", 0),
                   "error": str(j.get("error", ""))[:200],
                  "held": not opts.get(j.get("login"), True),
                   "next_try_in": max(0, j.get("next_try", 0) - now),
                   "size": fsize(p.parent / j.get("file", ""))}
                  for p, j in jobs if j.get("status") != "recording"],
        "derive": list(_derive_queue(cfg).keys()) if cfg.derive_file.exists() else [],
        "history": history,
    }


def web_files(cfg: Config) -> dict:
    """Same entries and states as `twrec files`. Only file names are exposed, not full paths."""
    now = time.time()
    files = []
    for e in local_files(cfg):
        f = {"login": e["login"], "date": e["date"], "file": e["path"].name, "size": e["size"],
             "status": e["status"], "identifier": e["identifier"]}
        if e["status"] == "failed":
            job = e["job"]
            f.update(error=str(job.get("error", ""))[:200], attempts=job.get("attempts", 0),
                     next_try_in=max(0, job.get("next_try", 0) - now))
        files.append(f)
    return {"files": files}


def parse_listen(s: str) -> tuple[str, int]:
    host, _, port = str(s).rpartition(":")
    if not port.isdigit():
        sys.exit(f"Invalid listen address: {s!r} (e.g. 8787 or 127.0.0.1:8787)")
    return host or "127.0.0.1", int(port)


def serve_web(cfg: Config, host: str, port: int) -> None:
    api = {"/api/state": web_snapshot, "/api/files": web_files}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in api:
                try:
                    body = json.dumps(api[path](cfg), ensure_ascii=False).encode()
                except Exception as e:
                    log.exception("Failed to build %s", path)
                    self.send_error(500, str(e))
                    return
                ctype = "application/json; charset=utf-8"
            elif path in ("/", "/index.html"):
                body, ctype = WEB_HTML.encode(), "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    log.info("Status page: http://%s:%d/", host, port)
    srv.serve_forever()


WEB_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>twrec</title>
<style>
:root{--bg:#f6f6f4;--card:#fff;--fg:#1d1d1b;--mut:#6b6b66;--line:#e4e3de;--rec:#d63a2f;--ok:#2f8a4f;--warn:#b7791f;--acc:#5b4bd6}
@media(prefers-color-scheme:dark){:root{--bg:#141413;--card:#1e1e1c;--fg:#ecebe6;--mut:#9a9992;--line:#2e2e2b;--rec:#ff6b5e;--ok:#5cc184;--warn:#e0a84a;--acc:#9d90ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,-apple-system,"Noto Sans TC",sans-serif}
main{max-width:1100px;margin:0 auto;padding:20px 16px 48px}
header{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;margin-bottom:16px}
h1{font-size:20px;margin:0}h2{font-size:13px;font-weight:600;color:var(--mut);text-transform:uppercase;letter-spacing:.06em;margin:26px 0 8px}
.mut{color:var(--mut)}.num{font-variant-numeric:tabular-nums}
.pill{display:inline-flex;align-items:center;gap:6px;padding:2px 10px;border-radius:99px;border:1px solid var(--line);font-size:12px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--mut)}.dot.on{background:var(--ok)}.dot.rec{background:var(--rec);animation:p 1.6s infinite}
@keyframes p{50%{opacity:.35}}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.tile .k{font-size:12px;color:var(--mut)}.tile .v{font-size:22px;font-weight:600;margin-top:2px}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:10px}
.card{background:var(--card);border:1px solid var(--line);border-left:3px solid var(--rec);border-radius:10px;padding:12px 14px}
.card .top{display:flex;justify-content:space-between;gap:8px}.card .name{font-weight:600;font-size:16px}
.card .title{margin:4px 0 10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.kv{display:grid;grid-template-columns:repeat(3,1fr);gap:6px}.kv .k{font-size:11px;color:var(--mut)}.kv .v{font-weight:600}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;color:var(--mut);font-weight:500}tr:last-child td{border-bottom:0}
td.r,th.r{text-align:right}.ell{max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bar{height:6px;background:var(--line);border-radius:3px;overflow:hidden;margin-top:8px}.bar i{display:block;height:100%;background:var(--acc)}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.tag{font-size:12px;padding:1px 8px;border-radius:99px;border:1px solid var(--line)}
.tag.ok{color:var(--ok)}.tag.bad{color:var(--rec)}.tag.wait{color:var(--warn)}
.empty{padding:14px;color:var(--mut);background:var(--card);border:1px dashed var(--line);border-radius:10px}
a{color:var(--acc);text-decoration:none}
.chip{display:inline-flex;align-items:center;gap:6px}
.filters{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-bottom:8px}
.filters select,.filters input{font:inherit;font-size:13px;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:6px;padding:3px 6px;color-scheme:light dark}
.scroll{max-height:480px;overflow:auto}
tr.grp td{background:var(--bg);font-weight:600}tr.grp .mut{font-weight:400}
</style></head><body><main>
<header><h1>twrec</h1><span id="run" class="pill"></span><span id="upd" class="mut num"></span></header>
<div class="tiles">
 <div class="tile"><div class="k">Recording</div><div class="v num" id="t-rec">–</div></div>
 <div class="tile"><div class="k">Write rate (total)</div><div class="v num" id="t-write">–</div></div>
 <div class="tile"><div class="k">Network ↓ in</div><div class="v num" id="t-rx">–</div></div>
 <div class="tile"><div class="k">Network ↑ out</div><div class="v num" id="t-tx">–</div></div>
 <div class="tile"><div class="k">Disk free</div><div class="v num" id="t-disk">–</div></div>
</div>
<h2>Recording</h2><div id="recs"></div>
<h2>Other channels</h2><div id="others" class="chips"></div>
<h2>Uploads</h2><div id="upload"></div>
<h2>Files on disk</h2>
<div class="filters">
 <select id="f-ch" aria-label="Channel"><option value="">All channels</option></select>
 <label class="mut">From <input type="date" id="f-from"></label>
 <label class="mut">To <input type="date" id="f-to"></label>
 <span id="f-sum" class="mut num"></span>
</div>
<div id="files" class="scroll"></div>
<h2>History</h2><div id="hist"></div>
</main><script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const B=n=>{if(n==null)return"–";const u=["B","KiB","MiB","GiB","TiB"];let i=0;while(n>=1024&&i<4){n/=1024;i++}return n.toFixed(i?1:0)+" "+u[i]};
const R=n=>n==null?"–":(n*8>=1e6?(n*8/1e6).toFixed(1)+" Mbps":(n*8/1e3).toFixed(0)+" kbps");
const T=s=>{if(s==null)return"–";s=Math.floor(s);const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;return(h?h+":":"")+String(m).padStart(h?2:1,"0")+":"+String(x).padStart(2,"0")};
const D=t=>{const d=new Date(t*1000);return d.toLocaleString(undefined,{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"})};
const ST={held:["Not uploading",""],uploaded:["Uploaded","ok"],ready:["Queued","wait"],remuxing:["Remuxing","wait"],uploading:["Uploading","wait"],failed:["Failed","bad"],recording:["Recording","wait"]};
const samples={};
const SW=c=>c.upload?"":`<span class="tag" title="Uploads disabled for this channel (via twrec set-upload or channels.txt)">Not uploading</span>`;
// Rate over a sliding window: streamlink writes a whole HLS segment (~2-6 s of video) at once,
// so two consecutive 2 s polls often see no growth. Averaging over `win` seconds smooths that out.
function rate(key,val,now,win=30,min=8){let a=samples[key];
 if(!a||val<a[a.length-1][1])a=samples[key]=[];
 a.push([now,val]);while(a.length>2&&now-a[1][0]>=win)a.shift();
 const[t0,v0]=a[0],dt=now-t0;return dt>=min?(val-v0)/dt:null}
async function tick(){
 let s;try{s=await(await fetch("api/state",{cache:"no-store"})).json()}catch(e){$("upd").textContent="Connection failed, retrying…";return}
 const now=s.now;
 const recs=s.channels.filter(c=>c.recording),others=s.channels.filter(c=>!c.recording);
 let wsum=0,wany=false;
 recs.forEach(c=>{const r=rate("w:"+c.login,c.bytes,now);c.rate=r;if(r!=null){wsum+=r;wany=true}});
 const rx=s.net?rate("rx",s.net[0],now,10,2):null,tx=s.net?rate("tx",s.net[1],now,10,2):null;
 let ur=null;if(s.upload&&s.upload.total){ur=rate("u:"+s.upload.file,s.upload.sent,now,10,2)}
 $("run").innerHTML=s.running?`<span class="dot on"></span>Watching · IA upload ${s.upload_enabled?"on":"off"}`:`<span class="dot"></span>Watcher not running`;
 $("upd").textContent=s.running&&s.last_check_ago!=null?`Last check ${Math.round(s.last_check_ago)}s ago`:"";
 $("t-rec").textContent=`${recs.length} / ${s.channels.length}`;
 $("t-write").textContent=recs.length?(wany?B(wsum)+"/s":"…"):"–";
 $("t-rx").textContent=R(rx);$("t-tx").textContent=R(tx);
 $("t-disk").textContent=s.disk?B(s.disk.free):"–";
 $("recs").innerHTML=recs.length?`<div class="cards">${recs.map(c=>`<div class="card">
  <div class="top"><span class="name"><span class="dot rec" style="display:inline-block;margin-right:6px"></span>${esc(c.name)}</span><span class="chip"><span class="mut">${esc(c.game)}</span>${SW(c)}</span></div>
  <div class="title" title="${esc(c.title)}">${esc(c.title)}</div>
  <div class="kv">
   <div><div class="k">Recorded</div><div class="v num">${T(c.rec_elapsed)}</div></div>
   <div><div class="k">Live for</div><div class="v num">${T(c.live_elapsed)}</div></div>
   <div><div class="k">Write</div><div class="v num">${c.rate!=null?B(c.rate)+"/s":"…"}</div></div>
   <div><div class="k">Segment</div><div class="v num">${B(c.seg_bytes)}</div></div>
   <div><div class="k">Segment time</div><div class="v num">${T(c.seg_elapsed)}</div></div>
   <div><div class="k">Bitrate</div><div class="v num">${c.rate!=null?R(c.rate):"…"}</div></div>
  </div>${c.segments>1?`<div class="mut" style="margin-top:6px">Segments overlapping</div>`:""}</div>`).join("")}</div>`:`<div class="empty">Nothing recording right now</div>`;
 $("others").innerHTML=others.map(c=>`<span class="chip"><span class="tag ${c.live?"wait":""}">${c.live?"● ":""}${esc(c.login)}${c.live?" waiting to record":""}</span>${SW(c)}</span>`).join("")||`<span class="mut">None</span>`;
 let u="";
 if(s.upload&&s.upload.total){const p=100*s.upload.sent/s.upload.total;
  u+=`<div class="tile" style="margin-bottom:10px"><div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap"><span>${esc(s.upload.file)} → <a href="https://archive.org/details/${esc(s.upload.identifier)}" target="_blank">${esc(s.upload.identifier)}</a></span><span class="num">${p.toFixed(1)}% · ${B(s.upload.sent)} / ${B(s.upload.total)} · ${ur!=null?R(ur):"…"}${ur>0?" · "+T((s.upload.total-s.upload.sent)/ur)+" left":""}</span></div><div class="bar"><i style="width:${p}%"></i></div></div>`}
 const q=s.queue.filter(j=>!(s.upload&&j.file===s.upload.file));
 if(q.length)u+=`<table><tr><th>File</th><th>Item</th><th class="r">Size</th><th>Status</th></tr>${q.map(j=>{const[l,c]=j.held?ST.held:ST[j.status]||[j.status,""];
  return`<tr><td class="ell">${esc(j.file)}</td><td>${esc(j.identifier||"")}</td><td class="r num">${B(j.size)}</td><td><span class="tag ${c}">${l}${j.status==="failed"?` · attempt ${j.attempts} · retry in ${Math.ceil(j.next_try_in/60)} min`:""}</span>${j.error?`<div class="mut ell" title="${esc(j.error)}">${esc(j.error)}</div>`:""}</td></tr>`}).join("")}</table>`;
 if(s.derive.length)u+=`<div class="mut" style="margin-top:8px">Awaiting derive: ${s.derive.map(esc).join(", ")}</div>`;
 $("upload").innerHTML=u||`<div class="empty">No files waiting to upload</div>`;
 $("hist").innerHTML=s.history.length?`<table><tr><th>Ended</th><th>Channel</th><th>Title</th><th class="r">Duration</th><th class="r">Size</th><th class="r">Avg</th><th>Upload</th></tr>${s.history.map(h=>{const[l,c]=ST[h.upload]||["–",""];
  return`<tr><td class="num">${D(h.end)}</td><td>${esc(h.login)}</td><td class="ell" title="${esc(h.title)}">${esc(h.title)}<div class="mut ell">${esc(h.file)}</div></td><td class="r num">${T(h.duration)}</td><td class="r num">${B(h.size)}</td><td class="r num">${h.duration?R(h.size/h.duration):"–"}</td><td>${h.upload==="uploaded"?`<a class="tag ok" href="https://archive.org/details/${esc(h.identifier)}" target="_blank">${l}</a>`:`<span class="tag ${c}" title="${esc(h.error||"")}">${l}</span>`}</td></tr>`}).join("")}</table>`:`<div class="empty">No history yet (only recordings finished by this version are logged)</div>`;
}
// Files on disk: same list and states as `twrec files`. Polled less often because it scans the disk.
const FC={recording:"wait",remuxing:"wait",uploading:"wait",queued:"wait",failed:"bad",missing:"bad"};
let files=null;
function drawFiles(){
 if(!files)return;
 const sel=$("f-ch"),logins=[...new Set(files.map(f=>f.login))],cur=sel.value;
 if(cur&&!logins.includes(cur))logins.push(cur); // keep the chosen filter even if its last file is gone
 const key=logins.join();
 if(sel.dataset.key!==key){sel.dataset.key=key;
  sel.innerHTML=`<option value="">All channels</option>`+logins.map(l=>`<option value="${esc(l)}">${esc(l)}</option>`).join("");sel.value=cur}
 const from=$("f-from").value,to=$("f-to").value;
 const list=files.filter(f=>(!cur||f.login===cur)&&(!from||f.date>=from)&&(!to||f.date<=to));
 const sum=a=>`${a.length} file${a.length===1?"":"s"} · ${B(a.reduce((n,f)=>n+f.size,0))}`;
 $("f-sum").textContent=sum(list);
 const groups={};list.forEach(f=>(groups[f.login]??=[]).push(f));
 $("files").innerHTML=list.length?`<table><tr><th>Date</th><th>File</th><th class="r">Size</th><th>Status</th><th>Item</th></tr>${Object.entries(groups).map(([login,a])=>
  `<tr class="grp"><td colspan="5">${esc(login)} <span class="mut num">${sum(a)}</span></td></tr>`+a.map(f=>{
   const up=f.status.startsWith("uploaded"),c=up?"ok":FC[f.status]||"";
   const item=up&&f.identifier?`<a href="https://archive.org/details/${esc(f.identifier)}" target="_blank">${esc(f.identifier)}</a>`:esc(f.identifier);
   return`<tr><td class="num" style="white-space:nowrap">${esc(f.date)}</td><td class="ell" title="${esc(f.file)}">${esc(f.file)}</td><td class="r num" style="white-space:nowrap">${B(f.size)}</td><td><span class="tag ${c}">${esc(f.status)}${f.status==="failed"?` · attempt ${f.attempts} · retry in ${Math.ceil(f.next_try_in/60)} min`:""}</span>${f.error?`<div class="mut ell" title="${esc(f.error)}">${esc(f.error)}</div>`:""}</td><td>${item}</td></tr>`}).join("")).join("")}</table>`
  :`<div class="empty">${files.length?"No recordings match the filter":"No recordings on disk"}</div>`;
}
async function tickFiles(){
 try{const r=await fetch("api/files",{cache:"no-store"});if(!r.ok)throw 0;files=(await r.json()).files;drawFiles()}
 catch(e){$("f-sum").textContent="Could not load files, retrying…"}
}
["f-ch","f-from","f-to"].forEach(i=>$(i).addEventListener("change",drawFiles));
tick();setInterval(tick,2000);
tickFiles();setInterval(tickFiles,10000);
</script></body></html>
"""


# ───────────────────────── CLI ─────────────────────────


def watcher_pid(cfg: Config) -> int | None:
    fd = try_lock(cfg.lock_file)
    if fd is not None:
        unlock(fd)
        return None
    try:
        return json.loads(cfg.state_file.read_text()).get("pid")
    except (OSError, ValueError):
        return -1


def cmd_init(args) -> None:
    cfg_path = Path(args.config)
    if cfg_path.exists():
        print(f"{cfg_path} already exists, not overwritten")
    else:
        cfg_path.write_text(DEFAULT_CONFIG, "utf-8")
        print(f"Created {cfg_path}; fill in your IA keys")
    ch = cfg_path.resolve().parent / "channels.txt"
    if not ch.exists():
        ch.write_text("# One Twitch channel per line (login name or URL)\n", "utf-8")
        print(f"Created {ch}")


def cmd_add(args) -> None:
    cfg = Config(Path(args.config))
    current = cfg.channels()
    new = []
    for c in args.channels:
        login = parse_login(c)
        if not login:
            print(f"Invalid channel: {c}")
        elif login in current or login in new:
            print(f"Already listed: {login}")
        else:
            new.append(login)
    if new:
        text = cfg.channels_file.read_text("utf-8") if cfg.channels_file.exists() else ""
        if text and not text.endswith("\n"):
            text += "\n"
        suffix = f" {NO_UPLOAD}" if args.no_upload else ""
        cfg.channels_file.write_text(text + "".join(f"{l}{suffix}\n" for l in new), "utf-8")
        print("Added: " + ", ".join(new) + (" (no upload)" if args.no_upload else "")
              + " (a running watcher picks this up on its next check)")


def cmd_rm(args) -> None:
    cfg = Config(Path(args.config))
    targets = {parse_login(c) for c in args.channels}
    if not cfg.channels_file.exists():
        return
    kept, removed = [], []
    for line in cfg.channels_file.read_text("utf-8").splitlines():
        c = parse_channel_line(line)
        login = c[0] if c else None
        if login in targets:
            removed.append(login)
        else:
            kept.append(line)
    cfg.channels_file.write_text("\n".join(kept) + "\n", "utf-8")
    print("Removed: " + (", ".join(removed) or "(none)") + " (recordings in progress are not interrupted)")


def cmd_ls(args) -> None:
    cfg = Config(Path(args.config))
    for c, up in read_channel_opts(cfg.channels_file).items():
        print(c if up else f"{c}  (no upload)")


DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def local_files(cfg: Config) -> list[dict]:
    """Every recording on disk (plus jobs whose file is missing), with its state, sorted by
    channel, date and name. Each entry: login, path, job_path, job, date, identifier, size, status."""
    opts = read_channel_opts(cfg.channels_file)
    verify = {Path(k).resolve(): e for k, e in _verify_queue(cfg).items()} if cfg.verify_file.exists() else {}
    jobs = {job_media(p, j).resolve(): (p, j) for p, j in list_jobs(cfg)}
    media = {f.resolve() for f in cfg.output_dir.glob("*/*")
             if f.suffix in MEDIA_SUFFIXES and not f.name.endswith(".part.mp4") and f.is_file()}
    out = []
    for f in sorted(media | set(jobs)):
        job_path, job = jobs.get(f, (None, None))
        v = verify.get(f)
        info = job or (v or {}).get("job") or {}
        try:
            st = f.stat()
        except OSError:  # missing, or remuxed/deleted since it was listed
            st = None
            if not job:
                continue
        login = info.get("login") or f.parent.name
        if job:
            status = job.get("status", "?")
            if not st:
                status = "missing"
            elif status in ("ready", "failed") and not opts.get(login, True):
                status = "held"  # uploads off for this channel
            elif status == "ready":
                status = "queued"
        elif v:
            if v.get("verified") and cfg.ia_delete:
                hrs = max(0, (v["uploaded"] + cfg.ia_keep_hours * 3600 - time.time()) / 3600)
                status = f"uploaded, auto-delete in {hrs:.1f} h"
            else:
                status = "uploaded, verifying"
        else:
            status = "local only"  # not tracked: uploaded and verified with delete_after_upload off, or copied in
        m = DATE_RE.search(f.name)
        date = info.get("date") or (m.group(0) if m else
                                    datetime.fromtimestamp(st.st_mtime, cfg.tz).strftime("%Y-%m-%d") if st else "?")
        out.append({"login": login, "path": f, "job_path": job_path, "job": job, "date": date,
                    "identifier": info.get("identifier") or (v or {}).get("identifier") or "",
                    "size": st.st_size if st else 0, "status": status})
    out.sort(key=lambda e: (e["login"], e["date"], e["path"].name))
    return out


def match_target(entry: dict, target: str) -> bool:
    """TARGET is a date (YYYY-MM-DD), a date range (FROM..TO, either end may be empty), or a file name (with or without extension)."""
    if ".." in target:
        lo, _, hi = target.partition("..")
        if all(not x or DATE_RE.fullmatch(x) for x in (lo, hi)):
            return (not lo or entry["date"] >= lo) and (not hi or entry["date"] <= hi)
    if DATE_RE.fullmatch(target):
        return entry["date"] == target
    return target in (entry["path"].name, entry["path"].stem)


def print_files(entries: list[dict]) -> None:
    login = None
    for e in entries:
        if e["login"] != login:
            login = e["login"]
            print(f"{login}")
        ident = f"  → {e['identifier']}" if e["identifier"] else ""
        print(f"  {e['date']}  {e['path'].name:<36} {human(e['size']):>10}  {e['status']}{ident}")


def cmd_files(args) -> None:
    cfg = Config(Path(args.config))
    logins = {l for c in args.channels if (l := parse_login(c))}
    entries = [e for e in local_files(cfg) if (not logins or e["login"] in logins)
               and (not args.date or match_target(e, args.date))]
    if not entries:
        print("No recordings on disk" + (" matching that" if logins or args.date else ""))
        return
    print_files(entries)
    print(f"\n{len(entries)} file(s), {human(sum(e['size'] for e in entries))}")


def delete_entry(e: dict) -> str | None:
    """Delete one recording and its job. Returns an error message if it is busy."""
    lock = None
    if e["job_path"]:
        lock = try_lock(lock_path(e["job_path"]))
        if lock is None:
            return "busy (recording, remuxing or uploading right now)"
    try:
        e["path"].unlink(missing_ok=True)
        if e["job_path"]:
            e["job_path"].unlink(missing_ok=True)
            lock_path(e["job_path"]).unlink(missing_ok=True)
        return None
    finally:
        unlock(lock)


def cmd_delete(args) -> None:
    cfg = Config(Path(args.config))
    login = parse_login(args.channel)
    entries = [e for e in local_files(cfg) if e["login"] == login
               and any(match_target(e, t) for t in args.targets)]
    if not entries:
        sys.exit(f"Nothing matches for {login}: {' '.join(args.targets)} (see `twrec files {login}`)")
    print_files(entries)
    print(f"\n{len(entries)} file(s), {human(sum(e['size'] for e in entries))} — local files only; IA is not touched")
    not_on_ia = [e for e in entries if e["job"] and e["status"] != "missing"]
    if not_on_ia:
        print(f"Warning: {len(not_on_ia)} of them are not uploaded to IA yet and will be lost")
    if args.dry_run:
        return
    if not args.yes:
        try:
            if input("Delete these? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Cancelled")
                return
        except EOFError:
            print("Cancelled (use -y to skip the prompt)")
            return
    deleted = 0
    for e in entries:
        err = delete_entry(e)
        if err:
            print(f"  skipped {e['path'].name}: {err}")
        else:
            deleted += 1
    gone = {str(e["path"]) for e in entries if not e["path"].exists()}
    if gone and cfg.base.exists():  # drop verify entries of deleted uploaded files
        _verify_queue(cfg, lambda q: [q.pop(k) for k in list(q) if str(Path(k).resolve()) in gone])
    print(f"Deleted {deleted} file(s)")


def cmd_set_upload(args) -> None:
    cfg = Config(Path(args.config))
    opts = read_channel_opts(cfg.channels_file)
    targets = {l for c in args.channels if (l := parse_login(c))}
    for t in sorted(targets - set(opts)):
        print(f"Not in channel list: {t}")
    on = args.state == "on"
    changed = set_channel_upload(cfg.channels_file, targets & set(opts), on)
    for t in sorted(targets & set(opts)):
        print(f"{t}: upload {'on' if on else 'off'}" + ("" if t in changed else " (unchanged)"))
    if changed:
        print("A running watcher applies this immediately" + (
            "; files kept locally will start uploading" if on else
            "; the current upload finishes, later files stay local"))


def cmd_check(args) -> None:
    cfg = Config(Path(args.config))
    logins = [parse_login(c) for c in args.channels] if args.channels else cfg.channels()
    logins = [l for l in logins if l]
    for login, s in Twitch(cfg.auth_token).check(logins).items():
        if s:
            print(f"● {login:<20} live  {s['title']}  [{s['game']}]  since {s['created_at']}")
        else:
            print(f"○ {login:<20} offline")


def cmd_status(args) -> None:
    cfg = Config(Path(args.config))
    pid = watcher_pid(cfg)
    state = {}
    if pid:
        try:
            state = json.loads(cfg.state_file.read_text())
        except (OSError, ValueError):
            pass
    if pid:
        ago = time.time() - state.get("last_check", time.time())
        print(f"Watcher: running (pid {pid}), last check {int(ago)}s ago, "
              f"IA upload: {'on' if state.get('upload_enabled') else 'off'}")
    else:
        print("Watcher: not running (start with `twrec run`)")
    print()
    opts = read_channel_opts(cfg.channels_file)
    chans = state.get("channels") or {c: {} for c in opts}
    for login, c in chans.items():
        login = login if opts.get(login, True) else f"{login} (no upload)"
        if c.get("recording"):
            f = Path(c["recording"])
            size = f.stat().st_size if f.exists() else 0
            dur = hms(time.time() - (c.get("rec_started") or time.time()))
            overlap = " (segments overlapping)" if c.get("segments", 0) > 1 else ""
            print(f"  ● REC  {login:<20} {dur}  segment {human(size):>10}  {c.get('title', '')}{overlap}")
        elif c.get("live"):
            print(f"  ● LIVE {login:<20} (waiting to record) {c.get('title', '')}")
        elif pid:
            print(f"  ○      {login:<20} offline")
        else:
            print(f"  ?      {login}")
    up = state.get("upload")
    jobs = list_jobs(cfg)
    print()
    if up and up.get("total"):
        pct = 100 * up["sent"] / up["total"]
        print(f"Uploading: {up['file']}  {pct:.1f}%  ({human(up['sent'])} / {human(up['total'])})"
              f"  → archive.org/details/{up['identifier']}")
    held = [j for _, j in jobs if j.get("status") != "recording"
            and not opts.get(j.get("login"), True)]
    waiting = [j for _, j in jobs if j.get("status") in ("ready", "remuxing", "uploading")
               and not (up and j.get("file") == up.get("file")) and j not in held]
    failed = [j for _, j in jobs if j.get("status") == "failed" and j not in held]
    print(f"Queued: {len(waiting)}, failed (will retry): {len(failed)}, held locally (upload off): {len(held)}")
    for j in waiting:
        print(f"  · {j['file']}  → {j.get('identifier', '?')}")
    pending = _derive_queue(cfg) if cfg.base.exists() else {}
    for ident, last in pending.items():
        wait = max(0, int(cfg.ia_derive_delay - (time.time() - last)))
        print(f"  ◇ {ident} awaiting derive ({'waiting for other files' if wait == 0 else f'in {wait // 60} min'})")
    for key, e in (_verify_queue(cfg) if cfg.base.exists() else {}).items():
        if e.get("verified"):
            hrs = max(0, (e["uploaded"] + cfg.ia_keep_hours * 3600 - time.time()) / 3600)
            print(f"  ✓ {e['file']}  MD5 verified, local copy deleted in {hrs:.1f} h")
        else:
            print(f"  ? {e['file']}  uploaded, waiting for IA to list it to verify MD5")
    for j in failed:
        mins = max(0, int((j.get("next_try", 0) - time.time()) / 60))
        print(f"  ✗ {j['file']}  failed {j.get('attempts')} time(s), retrying in {mins} min: "
              f"{str(j.get('error', ''))[:120]}")
    for j in held:
        print(f"  ‖ {j['file']}  (uploads off for {j.get('login')})")


def cmd_upload(args) -> None:
    """Upload pending files without watching (pairs with `run --no-upload`)."""
    cfg = Config(Path(args.config))
    if not ia_ready(cfg):
        sys.exit(1)

    def progress(sent, total):
        print(f"\r  {100 * sent / total:5.1f}%  {human(sent)} / {human(total)}", end="", flush=True)

    opts = read_channel_opts(cfg.channels_file)
    for path, job in list_jobs(cfg):
        if not opts.get(job.get("login"), True):
            continue  # uploads disabled for this channel
        # Never write `job` back here: it was read without the lock, and the watcher may have finished it since
        process_job(cfg, path, progress, retry=args.retry)
        print()
    maybe_derive(cfg, force=True)  # derive immediately for items with nothing still recording
    maybe_verify(cfg, check_now=True)


def main() -> None:
    p = argparse.ArgumentParser(prog="twrec", description="Record Twitch live streams and upload them to the Internet Archive")
    p.add_argument("-c", "--config", default="config.toml", help="config file path (default: ./config.toml)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create config.toml and channels.txt").set_defaults(fn=cmd_init)
    r = sub.add_parser("run", help="watch and record (foreground; Ctrl+C to stop)")
    r.add_argument("--no-upload", action="store_true", help="record only, do not upload")
    r.add_argument("--web", metavar="[HOST:]PORT", help="also serve the status page, e.g. 8787 (binds 127.0.0.1 by default)")
    r.set_defaults(fn=lambda a: Watcher(Config(Path(a.config)), not a.no_upload).run(a.web))
    sub.add_parser("status", help="show watcher/recording/upload status").set_defaults(fn=cmd_status)
    a = sub.add_parser("add", help="add channels")
    a.add_argument("channels", nargs="+")
    a.add_argument("--no-upload", action="store_true", help="record these channels without uploading")
    a.set_defaults(fn=cmd_add)
    s = sub.add_parser("set-upload", help="turn uploads on/off per channel: set-upload on|off CHANNEL...")
    s.add_argument("state", choices=["on", "off"])
    s.add_argument("channels", nargs="+")
    s.set_defaults(fn=cmd_set_upload)
    d = sub.add_parser("rm", help="remove channels")
    d.add_argument("channels", nargs="+")
    d.set_defaults(fn=cmd_rm)
    sub.add_parser("ls", help="list channels").set_defaults(fn=cmd_ls)
    f = sub.add_parser("files", help="list recordings on disk with their upload state")
    f.add_argument("channels", nargs="*")
    f.add_argument("--date", metavar="DATE", help="only this date (YYYY-MM-DD) or range (FROM..TO)")
    f.set_defaults(fn=cmd_files)
    x = sub.add_parser("delete", help="delete local recordings: delete CHANNEL DATE|FROM..TO|FILE...")
    x.add_argument("channel")
    x.add_argument("targets", nargs="+", metavar="TARGET",
                   help="date YYYY-MM-DD, range FROM..TO (either end may be empty), or file name")
    x.add_argument("-n", "--dry-run", action="store_true", help="only show what would be deleted")
    x.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    x.set_defaults(fn=cmd_delete)
    c = sub.add_parser("check", help="check who is live now (no recording)")
    c.add_argument("channels", nargs="*")
    c.set_defaults(fn=cmd_check)
    u = sub.add_parser("upload", help="process the upload queue only (no watching)")
    u.add_argument("--retry", action="store_true", help="retry failed jobs immediately too")
    u.set_defaults(fn=cmd_upload)
    w = sub.add_parser("web", help="serve the status page (read-only; can run separately from run)")
    w.add_argument("listen", nargs="?", default="8787", metavar="[HOST:]PORT",
                   help="default: 127.0.0.1:8787")
    w.set_defaults(fn=lambda a: serve_web(Config(Path(a.config)), *parse_listen(a.listen)))
    args = p.parse_args()

    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if args.cmd == "run":
        handlers.append(logging.FileHandler(Path(args.config).resolve().parent / "twrec.log",
                                            encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S", handlers=handlers)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    args.fn(args)
