"""YouTube as an upload target: OAuth, resumable uploads via the YouTube Data API v3, and checking
that YouTube processed the video.

Plain requests, like ia.py: the API needs only a few calls. The upload uses the resumable protocol
in chunks, and the session URL is kept in the job, so after a network error or a restart the upload
carries on where it was instead of starting over or creating a second video.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import math
import os
import re
import secrets
import select
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo

import requests

from . import util
from .config import YT_MAX_SECONDS, Config, part_vars
from .jobs import Interrupted, check_exit, count_packets, need_tools
from .util import Child, UploadError, check_stop, hms, human

log = logging.getLogger("twrec")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/youtube/v3"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
# upload: videos.insert; readonly: videos.list to see whether a private video was processed
SCOPES = ("https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly")
CHUNK = 64 << 20         # bytes per request; must be a multiple of 256 KiB
SESSION_MAX_AGE = 6 * 86400  # Google keeps a resumable session for about a week
UPLOAD_TRIES = 6         # attempts without progress before the job fails and is retried later
VERIFY_TIMES = (900, 1800)  # first check that YouTube processed the video, then the interval between checks
RETRYABLE = (429, 500, 502, 503, 504)
MAX_BYTES = 256 * 10**9  # the largest file YouTube takes (256 GB)
PACIFIC = ZoneInfo("America/Los_Angeles")


# ───────────────────────── OAuth ─────────────────────────

_tokens: dict[str, tuple[str, float]] = {}  # token file -> (access token, expiry)
_tokens_lock = threading.Lock()


def read_token(cfg: Config) -> dict | None:
    try:
        return json.loads(cfg.yt_token_file.read_text("utf-8"))
    except (OSError, ValueError):
        return None


def token_info(cfg: Config) -> dict | None:
    """Safe metadata about the stored YouTube token (never exposes refresh_token)."""
    tok = read_token(cfg)
    if not tok or not tok.get("refresh_token"):
        return None
    return {
        "channel_title": tok.get("channel_title", ""),
        "channel_id": tok.get("channel_id", ""),
        "authorized": tok.get("authorized", ""),
        "client_id_matches": not tok.get("client_id") or tok["client_id"] == cfg.yt_client_id,
    }


def access_token(cfg: Config, force: bool = False) -> str:
    """A current access token, refreshed with the stored refresh token when needed."""
    key = str(cfg.yt_token_file)
    with _tokens_lock:
        cached = _tokens.get(key)
        if cached and not force and cached[1] > time.time() + 60:
            return cached[0]
        tok = read_token(cfg)
        if not tok or not tok.get("refresh_token"):
            raise UploadError("YouTube is not authorized yet; run `twrec auth youtube`")
        if tok.get("client_id") and tok["client_id"] != cfg.yt_client_id:
            raise UploadError("the YouTube authorization was made with another client_id; "
                              "run `twrec auth youtube` again")
        try:
            r = requests.post(TOKEN_URL, data={
                "client_id": cfg.yt_client_id, "client_secret": cfg.yt_client_secret,
                "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"}, timeout=30)
            body = r.json()
        except (requests.RequestException, ValueError) as e:
            raise UploadError(f"could not refresh the YouTube access token: {e!r}") from None
        if r.status_code != 200 or "access_token" not in body:
            if body.get("error") == "invalid_grant":
                raise UploadError(
                    "the YouTube authorization expired or was revoked; run `twrec auth youtube` again "
                    "(an OAuth app in \"Testing\" status only gets 7-day tokens: publish it to production)")
            raise UploadError(f"could not refresh the YouTube access token: HTTP {r.status_code} "
                              f"{body.get('error', '')} {body.get('error_description', '')}".strip())
        _tokens[key] = (body["access_token"], time.time() + float(body.get("expires_in", 3600)))
        return body["access_token"]


def api(cfg: Config, method: str, url: str, headers: dict | None = None, retry_auth: bool = True,
        **kwargs) -> requests.Response:
    """An authorized request; on 401 the access token is refreshed and the request is made once more
    (unless retry_auth is off: a body that is read from a file cannot be sent twice)."""
    kwargs.setdefault("timeout", 60)
    for attempt in (1, 2) if retry_auth else (1,):
        h = {**(headers or {}), "Authorization": f"Bearer {access_token(cfg, force=attempt == 2)}"}
        r = requests.request(method, url, headers=h, **kwargs)
        if r.status_code != 401:
            break
    return r


def quota_reset(now: float | None = None) -> float:
    """When the daily quota of the YouTube Data API is reset: midnight Pacific time (plus a few minutes)."""
    t = datetime.fromtimestamp(time.time() if now is None else now, PACIFIC)
    reset = datetime.combine(t.date() + timedelta(days=1), datetime.min.time(), PACIFIC)
    return reset.timestamp() + 300


def api_error(r: requests.Response, what: str = "") -> UploadError:
    try:
        err = r.json()["error"]
        reason = (err.get("errors") or [{}])[0].get("reason", "") or err.get("status", "")
        msg = err.get("message", "")
    except (ValueError, LookupError, TypeError, AttributeError):
        reason, msg = "", r.text[:300]
    retry_at = None
    if reason in ("quotaExceeded", "dailyLimitExceeded"):
        retry_at = quota_reset()
        msg = f"{msg} (the daily API quota is used up; trying again after it resets at midnight Pacific time)"
    elif reason == "uploadLimitExceeded":
        retry_at = time.time() + 6 * 3600
    text = f"{what}HTTP {r.status_code} {reason}: {msg}".strip()
    return UploadError(" ".join(text.split())[:500], retry_at=retry_at)


class OAuthFlow:
    """Loopback PKCE OAuth flow for YouTube, shared by `twrec auth youtube` and the web UI."""

    def __init__(self, cfg: Config, port: int = 0, auto_exchange: bool = False, on_done=None):
        if not (cfg.yt_client_id and cfg.yt_client_secret):
            raise ValueError(
                "Set client_id and client_secret in the [youtube] section of the config first "
                "(an OAuth client of type \"Desktop app\", see the README)"
            )
        self.cfg = cfg
        self.verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(self.verifier.encode()).digest()
        ).rstrip(b"=").decode()
        self.state = secrets.token_urlsafe(16)
        self.auto_exchange = auto_exchange
        self._on_done = on_done
        self._lock = threading.Lock()
        self._closed = False
        self._got: dict[str, str] = {}
        self.got_event = threading.Event()
        self.status = "waiting"  # waiting | done | error | cancelled
        self.message = ""
        self.channel: dict = {}
        self.created = time.monotonic()

        flow = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                if "code" not in q and "error" not in q:
                    self.send_error(404)
                    return
                body = "twrec: authorization received, you can close this tab.".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                flow._receive_callback(q)

            def log_message(self, *args):
                pass

        self.srv = HTTPServer(("127.0.0.1", port), Handler)
        self.redirect_uri = f"http://127.0.0.1:{self.srv.server_port}"
        self.auth_url = AUTH_URL + "?" + urlencode({
            "client_id": cfg.yt_client_id, "redirect_uri": self.redirect_uri, "response_type": "code",
            "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "state": self.state,
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def _receive_callback(self, q: dict[str, str]) -> None:
        with self._lock:
            if self._got or self.status != "waiting":
                return
            self._got.update(q)
        self.got_event.set()
        if self.auto_exchange:
            threading.Thread(target=self._auto_complete, args=(q,), daemon=True).start()

    def _auto_complete(self, q: dict[str, str]) -> None:
        try:
            self.exchange(q)
        except ValueError:
            pass
        finally:
            self.close()
            if self._on_done:
                try:
                    self._on_done(self)
                except Exception:
                    log.exception("YouTube OAuth completion callback failed")

    def finish_url(self, url_str: str) -> dict:
        """Complete the flow using a pasted redirect URL. Returns channel info dict or raises ValueError."""
        q = {k: v[0] for k, v in parse_qs(urlparse(url_str.strip()).query).items()}
        if "code" not in q and "error" not in q:
            raise ValueError("That is not the URL of the redirect (it contains code=...)")
        try:
            return self.exchange(q)
        finally:
            self.close()

    def exchange(self, got: dict[str, str]) -> dict:
        """Exchange the OAuth callback params for tokens and write youtube_token.json."""
        with self._lock:
            if self.status == "done":
                return self.channel
            if self.status == "cancelled":
                raise ValueError("Authorization was cancelled")
            try:
                channel, msg = self._do_exchange(got)
            except ValueError as e:
                self.status = "error"
                self.message = str(e)
                raise
            self.status = "done"
            self.channel = channel
            self.message = msg
            return channel

    def _do_exchange(self, got: dict[str, str]) -> tuple[dict, str]:
        cfg = self.cfg
        if "error" in got:
            raise ValueError(f"Authorization failed: {got['error']}")
        if got.get("state") != self.state:
            raise ValueError("Authorization failed: the answer is not for this request (state does not match)")
        try:
            r = requests.post(TOKEN_URL, data={
                "code": got["code"], "client_id": cfg.yt_client_id, "client_secret": cfg.yt_client_secret,
                "code_verifier": self.verifier, "grant_type": "authorization_code",
                "redirect_uri": self.redirect_uri}, timeout=30)
            body = r.json()
        except (requests.RequestException, ValueError) as e:
            raise ValueError(f"Could not get a token: {e!r}") from None
        if "refresh_token" not in body:
            raise ValueError(
                f"Could not get a token: HTTP {r.status_code} {body.get('error', '')} "
                f"{body.get('error_description', '')}".strip()
            )
        granted = set(body.get("scope", "").split())
        missing = [s for s in SCOPES if s not in granted]
        if missing:
            raise ValueError(
                "Not all permissions were granted (missing " + ", ".join(missing) + "); run it again and allow both"
            )
        channel = {}
        try:
            c = requests.get(f"{API}/channels", params={"part": "snippet", "mine": "true"},
                             headers={"Authorization": f"Bearer {body['access_token']}"}, timeout=30)
            items = c.json().get("items") or []
            if items:
                channel = {"channel_id": items[0]["id"], "channel_title": items[0]["snippet"]["title"]}
        except (requests.RequestException, ValueError, LookupError):
            pass
        tok = {"refresh_token": body["refresh_token"], "client_id": cfg.yt_client_id, "scope": body.get("scope", ""),
               "authorized": datetime.now(timezone.utc).isoformat(), **channel}
        write_private(cfg.yt_token_file, json.dumps(tok, ensure_ascii=False, indent=2))
        with _tokens_lock:
            _tokens[str(cfg.yt_token_file)] = (body["access_token"], time.time() + float(body.get("expires_in", 3600)))
        if channel:
            msg = f'Authorized YouTube channel "{channel["channel_title"]}" ({channel["channel_id"]})'
        else:
            msg = "Authorized, but this Google account has no YouTube channel yet: create one before uploading"
        return channel, msg

    def cancel(self) -> None:
        with self._lock:
            if self.status == "waiting":
                self.status = "cancelled"
                self.message = "Cancelled"
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self.srv.shutdown()
        finally:
            self.srv.server_close()


def authorize(cfg: Config, port: int = 0) -> None:
    """`twrec auth youtube`: OAuth for installed apps (loopback redirect with PKCE). Works headless too:
    the redirect to 127.0.0.1 then fails to load in the browser, and the user pastes its URL here."""
    try:
        flow = OAuthFlow(cfg, port=port, auto_exchange=False)
    except ValueError as e:
        sys.exit(str(e))
    print("Open this URL in a browser and allow access with the Google account of your YouTube channel:\n")
    print(flow.auth_url)
    print(f"\nWaiting for the redirect to {flow.redirect_uri} ...\n"
          "If the browser is on another machine, that page will not load: copy its URL from the\n"
          "address bar and paste it here, then press Enter.")
    got: dict[str, str] = {}
    stdin = True
    try:
        while not got and not flow.got_event.is_set():
            if not stdin:
                flow.got_event.wait(0.5)
                continue
            try:
                ready, _, _ = select.select([sys.stdin], [], [], 0.5)
                line = sys.stdin.readline() if ready else None
            except (OSError, ValueError):  # no usable stdin
                line = ""
            if line is None:
                continue
            if not line:
                stdin = False  # no terminal: only the redirect can answer
                continue
            q = {k: v[0] for k, v in parse_qs(urlparse(line.strip()).query).items()}
            if "code" in q or "error" in q:
                got.update(q)
            elif line.strip():
                print("That is not the URL of the redirect (it contains code=...); try again.")
        if not got:
            got = dict(flow._got)
    except KeyboardInterrupt:
        sys.exit("\nCancelled")
    finally:
        flow.close()
    try:
        channel = flow.exchange(got)
    except ValueError as e:
        sys.exit(str(e))
    if channel:
        print(f"\nAuthorized: YouTube channel \"{channel['channel_title']}\" ({channel['channel_id']})")
    else:
        print("\nAuthorized, but this Google account has no YouTube channel yet: create one before uploading")
    print(f"Saved to {cfg.yt_token_file} (keep it private). A running `twrec run` picks it up by itself.")


def write_private(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


# ───────────────────────── Upload ─────────────────────────


def clean(s: str) -> str:
    """YouTube rejects < and > in titles and descriptions."""
    return re.sub(r"[<>]", "", s)


def video_body(cfg: Config, job: dict, part: tuple[int, int] | None = None) -> dict:
    """The video resource for videos.insert, from the [youtube] templates, within YouTube's limits.
    part: (i, n) for part i of n of a file that is too long for one video."""
    v = part_vars(job)
    mark, note = (f" ({part[0]}/{part[1]})", f"\n\nPart {part[0]} of {part[1]}") if part else ("", "")
    title = " ".join(clean(cfg.yt_title.format(**v)).split())[:100 - len(mark)].strip() or f"{v['login']} {v['date']}"
    title += mark
    desc = clean(cfg.yt_description.format(**v)).encode()[:5000 - len(note)].decode("utf-8", "ignore") + note
    tags, total = [], 0
    for t in cfg.yt_tags:
        t = " ".join(clean(str(t).format(**v)).replace(",", " ").split())
        cost = len(t) + (2 if " " in t else 0) + (1 if tags else 0)  # quoted if it has spaces, comma-separated
        if t and t not in tags and total + cost <= 500:
            tags.append(t)
            total += cost
    body = {
        "snippet": {"title": title, "description": desc, "tags": tags, "categoryId": cfg.yt_category},
        "status": {"privacyStatus": cfg.yt_privacy, "selfDeclaredMadeForKids": cfg.yt_made_for_kids},
    }
    try:
        rec = datetime.fromisoformat(job["recorded_at"]).astimezone(timezone.utc)
        body["recordingDetails"] = {"recordingDate": rec.strftime("%Y-%m-%dT%H:%M:%SZ")}
    except (KeyError, ValueError, TypeError):
        pass
    return body


class _Chunk:
    """Up to `length` bytes of f from its current position, with progress across the whole file."""

    def __init__(self, f, length: int, base: int, total: int, progress):
        self.f, self.left, self.size, self.base, self.total, self.progress = f, length, length, base, total, progress
        self.sent = 0

    def __len__(self):
        return self.size

    def read(self, n=-1):
        check_stop()  # twrec is stopping: give up the upload (resumes on the next run)
        n = self.left if n is None or n < 0 else min(n, self.left)
        chunk = self.f.read(min(n, 1 << 20))
        self.left -= len(chunk)
        self.sent += len(chunk)
        self.progress(self.base + self.sent, self.total)
        return chunk


def start_session(cfg: Config, job: dict, media: Path, size: int | None, part: tuple[int, int] | None = None) -> str:
    """Start a resumable upload of size bytes (None: not known yet, see stream_part)."""
    ctype = "video/mp4" if media.suffix == ".mp4" or part else "video/mp2t" if media.suffix == ".ts" else "video/x-flv" if media.suffix == ".flv" else "video/*"
    body = video_body(cfg, job, part)
    headers = {"Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Type": ctype}
    if size is not None:
        headers["X-Upload-Content-Length"] = str(size)
    r = api(cfg, "POST", UPLOAD_URL, params={
        "uploadType": "resumable", "part": ",".join(body), "notifySubscribers": str(cfg.yt_notify).lower()},
        headers=headers, data=json.dumps(body).encode(), timeout=60)
    if r.status_code != 200 or not r.headers.get("Location"):
        raise api_error(r, "could not start the upload: ")
    return r.headers["Location"]


def query_session(cfg: Config, url: str, size: int | None):
    """Where a resumable upload stands: the number of bytes YouTube has, the video resource if it is
    complete, or None if the session is gone. size: None if it is not known yet."""
    r = api(cfg, "PUT", url, headers={"Content-Range": f"bytes */{'*' if size is None else size}",
                                      "Content-Length": "0"}, timeout=60)
    return session_answer(r)


def session_answer(r: requests.Response):
    if r.status_code in (200, 201):
        return r.json()
    if r.status_code == 308:
        m = re.fullmatch(r"bytes=0-(\d+)", r.headers.get("Range", ""))
        return int(m[1]) + 1 if m else 0
    if r.status_code in (404, 410):
        return None
    if r.status_code in RETRYABLE or r.status_code == 401:  # 401: the access token expired, query_session refreshes it
        raise requests.RequestException(f"HTTP {r.status_code}")
    raise api_error(r)


# ───────────────────────── Files too long for one video ─────────────────────────
# A file longer than max_duration (or larger than 256 GB) is either not uploaded (too_long = "block") or
# uploaded as several videos (too_long = "split"). Nothing is written to disk for that: for each part,
# ffmpeg reads that stretch of the file and writes it to a pipe as a fragmented mp4 (a plain mp4 cannot
# be written to a pipe), which is uploaded as it comes. Each part has exactly the packets of the original
# from one keyframe up to the next part's, copied as they are (not re-encoded):
# - each boundary is half a tick before a keyframe, so that every part starts with one
# - ffmpeg reads a little past both ends of the part (MARGIN), and the noise bitstream filter drops the
#   packets outside of it. All parts test against the same boundaries, so every packet goes to exactly
#   one part (-ss / -to alone are not exact: ffmpeg would put some packets into two parts)
# - ffmpeg also lists every packet it read (framecrc, with the original timestamps), and ffprobe counts
#   the packets of the fragmented mp4. Only once ffmpeg is done are the last bytes sent, which is what
#   makes the upload a video. Before that, the list has to show that ffmpeg read past both ends of the
#   part (so nothing at its edges is missing), that the part starts with a keyframe and has exactly the
#   packets that it should, and for the last part, that all parts together have as many as the original
# - once YouTube has processed the videos, each has to be as long as its part (see verify)
# ffmpeg makes the same bytes every time, so after a restart the upload of a part carries on where it
# was; a hash of what was sent before checks that.

FMP4 = ["-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof"]
MARGIN = 10  # seconds that ffmpeg reads past each end of a part
DURATION_SLACK = (3.0, 0.002)  # how far YouTube's length of a part may be off: seconds, plus a fraction of it


def policy(cfg: Config) -> str:
    """The settings that decide whether a file is blocked (see UploadError.blocked): a file blocked
    under other settings is tried again."""
    return f"{cfg.yt_too_long}:{cfg.yt_max_duration}"


def media_duration(path: Path) -> float | None:
    """The length of a video in seconds by ffprobe, or None if ffprobe is not installed or cannot tell.
    Raises ValueError if ffprobe fails, Interrupted if it was stopped."""
    if not shutil.which("ffprobe"):
        return None
    r = util.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", "-i", str(path)],
                 capture_output=True, text=True, errors="replace")
    check_exit("ffprobe", r.returncode, r.stderr)
    try:
        d = float(json.loads(r.stdout)["format"]["duration"])
    except (ValueError, LookupError, TypeError):
        return None  # e.g. "N/A"
    return d if math.isfinite(d) and d >= 0 else None


def probe(state: dict, media: Path, of: list, save) -> float | None:
    """media_duration, kept in the target's state so that it is only run once per file."""
    p = state.get("probe")
    if p and p.get("of") == of:
        return p.get("duration")
    check_stop()
    why = "is ffprobe installed?"
    try:
        d = media_duration(media)
    except Interrupted:
        check_stop()
        raise UploadError(f"ffprobe was stopped while reading the length of {media.name}") from None
    except OSError as e:
        raise UploadError(f"could not read the length of {media.name}: {e}") from None
    except ValueError as e:  # not worth failing for: YouTube may well take it
        d, why = None, str(e)
    if d is None:
        log.warning("Could not read the length of %s (%s); uploading it to YouTube without checking it",
                    media.name, why)
    state["probe"] = {"of": of, "duration": d}
    save()
    return d


def parts_needed(cfg: Config, duration: float | None, size: int) -> int:
    """How many videos a file of this length and size has to be cut into (1: it fits in one)."""
    n = 1
    if cfg.yt_max_duration and duration is not None and duration > cfg.yt_max_duration:
        n = math.ceil(duration / cfg.yt_max_duration)
    if size > MAX_BYTES:  # sizes are not even across a file: aim a little lower
        n = max(n, math.ceil(size / (MAX_BYTES * 0.9)))
    return n


def too_long(cfg: Config, media: Path, duration: float | None, size: int) -> str:
    over = []
    if cfg.yt_max_duration and duration is not None and duration > cfg.yt_max_duration:
        over.append(f"{hms(duration)} long, over max_duration {hms(cfg.yt_max_duration)}")
    if size > MAX_BYTES:
        over.append(f"{human(size)}, over YouTube's 256 GB")
    return f"{media.name} is {' and '.join(over)}"


_can_split: bool | None = None


def ffmpeg_can_split() -> bool:
    """Whether ffmpeg can drop packets by an expression of their timestamps (the noise bitstream filter's
    drop=..., FFmpeg 5.0 and later; before, it only took a number). Asked once."""
    global _can_split
    if _can_split is None:
        try:
            r = util.run(["ffmpeg", "-hide_banner", "-h", "bsf=noise"], capture_output=True, text=True, errors="replace")
            _can_split = bool(re.search(r"^\s*-drop\s+<string>", r.stdout, re.M))
        except OSError:
            _can_split = False
    return _can_split


def ffmpeg_version() -> str:
    try:
        r = util.run(["ffmpeg", "-version"], capture_output=True, text=True, errors="replace")
        m = re.match(r"ffmpeg version (\S+)", r.stdout)
        return m[1] if m else "unknown version"
    except OSError:
        return "none"


def ffprobe_json(args: list[str]) -> dict:
    r = util.run(["ffprobe", "-v", "error", *args, "-of", "json"], capture_output=True, text=True, errors="replace")
    check_exit("ffprobe", r.returncode, r.stderr)
    return json.loads(r.stdout)


def source_info(media: Path) -> dict:
    """What plan_split and PartStream need to know about media: its video and audio streams (anything
    else is left out of the parts) with their time bases, where it starts, and how many packets of each
    type it has: from the index of an mp4, otherwise by reading the whole file."""
    need_tools("ffmpeg", "ffprobe")
    info = ffprobe_json(["-show_entries", "stream=index,codec_type,codec_name,time_base,nb_frames:format=start_time",
                         "-i", str(media)])
    streams, totals = [], Counter()
    for st in info.get("streams", []):
        if st.get("codec_type") in ("video", "audio"):
            num, den = (int(x) for x in st["time_base"].split("/"))
            streams.append({"index": st["index"], "type": st["codec_type"], "codec": st.get("codec_name", ""),
                            "tb": [num, den]})
            totals[st["codec_type"]] += int(st["nb_frames"]) if str(st.get("nb_frames", "")).isdigit() else 0
    if not any(st["type"] == "video" for st in streams):
        raise ValueError(f"{media.name} has no video")
    if media.suffix != ".mp4" or not all(totals[st["type"]] for st in streams):
        totals = count_packets(media)  # no index to tell: one more read of the file, but nothing written
    try:
        start = float(info["format"]["start_time"])
    except (LookupError, TypeError, ValueError):
        start = 0.0
    return {"streams": streams, "totals": dict(totals), "start": start}


def keyframe_after(media: Path, video: dict, t: float) -> int:
    """The timestamp (in the video's time base) of the first keyframe at or after t seconds. Only reads
    from there on: an mp4's index says where that is."""
    num, den = video["tb"]
    for window in (60, 900):
        out = ffprobe_json(["-select_streams", str(video["index"]), "-read_intervals", f"{t:.6f}%+{window}",
                            "-show_entries", "packet=pts,flags", "-i", str(media)])
        for pk in out.get("packets", []):
            pts = pk.get("pts")
            if "K" in pk.get("flags", "") and isinstance(pts, int) and pts * (num / den) >= t:
                return pts
    raise ValueError(f"no keyframe within 15 minutes after {hms(t)}")


def plan_split(media: Path, info: dict, duration: float, n: int) -> list[float]:
    """Where to cut media into n parts of about the same length: n - 1 boundaries in seconds, each half
    a tick of the video's time base before a keyframe (so that no packet is ever right on one)."""
    video = next(st for st in info["streams"] if st["type"] == "video")
    num, den = video["tb"]
    bounds: list[float] = []
    for i in range(1, n):
        check_stop()
        b = (keyframe_after(media, video, info["start"] + duration * i / n) - 0.5) * (num / den)
        if bounds and b <= bounds[-1]:
            raise ValueError("its keyframes are too far apart to cut it into parts")
        bounds.append(b)
    edges = [info["start"], *bounds, info["start"] + duration]
    if max(b - a for a, b in zip(edges, edges[1:])) > YT_MAX_SECONDS:
        raise ValueError("its keyframes are too far apart to cut it into parts short enough for YouTube")
    return bounds


class PartStream:
    """ffmpeg writing the part [lo, hi) of media (None: from its start / to its end) to a pipe as a
    fragmented mp4: read() it, then check() it. Use it in a with block."""

    def __init__(self, media: Path, streams: list[dict], lo: float | None, hi: float | None, start: float = 0.0):
        self.streams, self.lo, self.hi = streams, lo, hi
        drop = ([f"lt(pts*tb\\,{lo!r})"] if lo is not None else []) + ([f"gte(pts*tb\\,{hi!r})"] if hi is not None else [])
        maps = [x for st in streams for x in ("-map", f"0:{st['index']}")] + ["-c", "copy"]
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "error"]
        # Input -ss / -to are relative to the file's start_time, even with -copyts (matters for .ts files)
        if lo is not None:
            cmd += ["-ss", f"{max(0.0, lo - start - MARGIN):.6f}"]
        if hi is not None:
            cmd += ["-to", f"{max(0.0, hi - start + MARGIN):.6f}"]
        cmd += ["-copyts", "-i", str(media), *maps]
        for i, st in enumerate(streams):
            # Giving -bsf replaces the filter that ffmpeg adds by itself for AAC from a .ts
            chain = (["noise=drop=" + "+".join(drop)] if drop else []) + (["aac_adtstoasc"] if st.get("codec") == "aac" else [])
            if chain:
                cmd += [f"-bsf:{i}", ",".join(chain)]
        r, w = os.pipe()
        # The second output lists every packet read, before any is dropped, with its original timestamps
        cmd += [*FMP4, "pipe:1", *maps, "-avoid_negative_ts", "disabled", "-f", "framecrc", f"pipe:{w}"]
        self.kept: Counter = Counter()  # packets in the part, by type, by the packet list
        self.before: set[int] = set()  # streams that ffmpeg read from before lo / after hi
        self.after: set[int] = set()
        self.starts_with_key: bool | None = None
        self.bad: str | None = None
        self.err = ""
        self.probe_out = b""
        self.size = 0
        try:
            self.p = Child(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           pass_fds=(w,))
        except BaseException:
            os.close(r)
            raise
        finally:
            os.close(w)
        try:  # counts the packets of what is sent: fed by read()
            self.probe = Child(["ffprobe", "-v", "error", "-count_packets", "-show_entries",
                                "stream=index,nb_read_packets", "-of", "json", "-i", "pipe:0"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except BaseException:
            os.close(r)
            self.p.kill()
            self.p.__exit__(None, None, None)
            raise
        self.threads = [threading.Thread(target=self._packets, args=(r,), daemon=True),
                        threading.Thread(target=self._stderr, daemon=True),
                        threading.Thread(target=self._probe_out, daemon=True)]
        for t in self.threads:
            t.start()

    def _packets(self, fd: int) -> None:
        tb: dict[int, float] = {}
        with open(fd, encoding="ascii", errors="replace") as f:
            for line in f:
                if line.startswith("#"):
                    if m := re.match(r"#tb (\d+): (\d+)/(\d+)", line):
                        tb[int(m[1])] = int(m[2]) / int(m[3])
                    continue
                fields = [x.strip() for x in line.split(",")]
                try:
                    i, pts = int(fields[0]), int(fields[2])
                    t = pts * tb[i]  # just as the noise filter computes pts*tb
                    kind = self.streams[i]["type"]
                except (ValueError, LookupError):
                    self.bad = self.bad or f"unexpected packet in ffmpeg's list: {line.strip()[:80]!r}"
                    continue
                if self.lo is not None and t < self.lo:
                    self.before.add(i)
                elif self.hi is not None and t >= self.hi:
                    self.after.add(i)
                else:
                    self.kept[kind] += 1
                    if kind == "video" and self.starts_with_key is None:
                        # framecrc adds "F=0x.." to packets whose flags are not just "key"
                        flags = next((x for x in fields[6:] if x.startswith("F=")), None)
                        self.starts_with_key = flags is None or bool(int(flags[2:], 16) & 1)

    def _stderr(self) -> None:
        self.err = self.p.stderr.read().decode("utf-8", "replace")

    def _probe_out(self) -> None:
        self.probe_out = self.probe.stdout.read()

    def read(self, n: int) -> bytes:
        data = self.p.stdout.read(n)
        if data:
            self.size += len(data)
            try:
                self.probe.stdin.write(data)
            except BrokenPipeError:
                pass  # ffprobe is gone: check() says so
        else:
            self._close_probe()
        return data

    def _close_probe(self) -> None:
        try:
            self.probe.stdin.close()
        except BrokenPipeError:
            pass

    def check(self, label: str) -> Counter:
        """Once read() returned everything: raise Interrupted or ValueError unless the part is complete
        and exact (see the top of this section). Returns its packets by type."""
        self._close_probe()
        self.p.wait()
        self.probe.wait()
        for t in self.threads:
            t.join()
        if self.p.returncode == 255 and not util.STOP.is_set() and self.err.strip():
            # ffmpeg also exits with 255 when it fails, not only when it is stopped
            raise ValueError(f"ffmpeg failed: {self.err.strip()[-300:]}")
        check_exit("ffmpeg", self.p.returncode, self.err)
        check_exit("ffprobe", self.probe.returncode)
        what = f"part {label}"
        if self.bad:
            raise ValueError(f"{what}: {self.bad}")
        everything = set(range(len(self.streams)))
        if self.lo is not None and self.before != everything:
            raise ValueError(f"{what}: ffmpeg did not read from before the part's start")
        if self.hi is not None and self.after != everything:
            raise ValueError(f"{what}: ffmpeg did not read past the part's end")
        if not self.kept["video"]:
            raise ValueError(f"{what} has no video")
        if self.lo is not None and not self.starts_with_key:
            raise ValueError(f"{what} does not start with a keyframe")
        sent = Counter()  # the mp4's streams are in the order of self.streams
        for st in json.loads(self.probe_out or b"{}").get("streams", []):
            if isinstance(st.get("index"), int) and st["index"] < len(self.streams):
                sent[self.streams[st["index"]]["type"]] += int(st.get("nb_read_packets", 0))
        if sent != self.kept:
            raise ValueError(f"{what}: the mp4 has {dict(sent)} packets, but should have {dict(self.kept)}")
        return self.kept

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._close_probe()
        for p in (self.p, self.probe):
            if p.poll() is None:
                p.kill()
            p.__exit__(None, None, None)
        for t in self.threads:
            t.join(5)


class Restart(Exception):
    """The upload of a part has to start over in a new session."""


def upload(cfg: Config, job: dict, state: dict, media: Path, progress, save) -> dict:
    """Upload a job's media file as a new video, or carry on with the upload started earlier; returns
    what to keep about it. save() writes the job, which keeps the upload session in state.

    First its length is checked (ffprobe): a file longer than max_duration (or larger than 256 GB) is
    either uploaded in parts, each as a video of its own (too_long = "split", see above), or not at
    all (too_long = "block"). state["split"] keeps track of the parts, so a restart carries on."""
    st = media.stat()
    size, of = st.st_size, [media.name, st.st_size, st.st_mtime_ns]
    split = state.get("split")
    if split and split.get("of") != of:  # the file was replaced (e.g. `twrec resolve`): start over
        log.warning("%s changed since its upload to YouTube in parts began; starting over", media.name)
        state.pop("split", None)
        save()
    if not state.get("split"):
        duration = probe(state, media, of, save)
        n = parts_needed(cfg, duration, size)
        if n == 1:
            return upload_file(cfg, job, state, media, progress, save)
        why = too_long(cfg, media, duration, size)
        if cfg.yt_too_long == "block":
            raise UploadError(f"{why}: not uploaded to YouTube (too_long = \"block\"); set too_long = \"split\" "
                              "to upload it in parts, or upload it yourself", blocked=policy(cfg))
        if not duration:  # too large, but without a positive length it cannot be cut by time
            raise UploadError(f"{why}, and ffprobe cannot read its length to cut it into parts")
        if not ffmpeg_can_split():
            raise UploadError(f"{why}: uploading it in parts needs FFmpeg 5.0 or later (installed: "
                              f"{ffmpeg_version()}); update it, then retry (`twrec upload --retry`)", blocked=policy(cfg))
        log.info("%s: uploading it to YouTube in %d parts", why, n)
        try:
            check_stop()
            info = source_info(media)
            bounds = plan_split(media, info, duration, n)
        except Interrupted:
            check_stop()
            raise UploadError(f"ffprobe was stopped while planning the parts of {media.name}") from None
        except (OSError, ValueError, LookupError) as e:
            raise UploadError(f"cannot cut {media.name} into parts: {e}") from None
        state.pop("session", None)  # an earlier upload of the whole file is of no use now
        state["split"] = {"of": of, "duration": duration, "start": info["start"], "bounds": bounds,
                          "streams": info["streams"], "totals": info["totals"], "parts": [{} for _ in range(n)]}
        save()
    return upload_parts(cfg, job, state, media, progress, save)


def part_edges(split: dict) -> list[float]:
    return [split["start"], *split["bounds"], split["start"] + split["duration"]]


def upload_parts(cfg: Config, job: dict, state: dict, media: Path, progress, save) -> dict:
    split = state["split"]
    parts = split["parts"]
    for i, part in enumerate(parts, 1):
        if not part.get("video_id"):
            check_stop()
            part["video_id"] = upload_part(cfg, job, split, i, media, progress, save)
            part.pop("session", None)
            save()
    edges = part_edges(split)
    ids = [p["video_id"] for p in parts]
    return {"video_id": ids[0], "videos": ids, "durations": [b - a for a, b in zip(edges, edges[1:])]}


def upload_part(cfg: Config, job: dict, split: dict, i: int, media: Path, progress, save) -> str:
    """Upload part i (counting from 1) of split as a video, or carry on with its upload; returns its id."""
    part, n = split["parts"][i - 1], len(split["parts"])
    label = f"{i}/{n}"
    edges = part_edges(split)
    if split.get("known_size") and "size" not in part:
        measure_part(split, i, media, progress)
        save()
    expect = part.get("size") or max(1, int(split["of"][1] * (edges[i] - edges[i - 1]) / split["duration"]))  # about its size
    for _ in range(3):
        sess, at = part.get("session"), None
        if (sess and sess.get("of") == [*split["of"], i, n] and time.time() - sess.get("created", 0) < SESSION_MAX_AGE
                and not (split.get("known_size") and sess.get("total") is None)):
            try:
                at = query_session(cfg, sess["url"], sess.get("total"))
            except requests.RequestException as e:
                check_stop()
                raise UploadError(f"could not check the earlier upload of part {label}: {e!r}") from None
            if isinstance(at, dict):
                return finished(part, save, at, media, resumed=True, label=label)["video_id"]
            if at is not None:
                log.info("Resuming YouTube upload of part %s of %s at %s", label, media.name, human(at))
        if at is None:
            check_stop()
            size = part.get("size") if split.get("known_size") else None
            url = start_session(cfg, job, media, size, (i, n))
            sess = part["session"] = {"url": url, "of": [*split["of"], i, n], "created": time.time(),
                                      "sent": 0, "sha": hashlib.sha256().hexdigest()}
            if size is not None:
                sess["total"] = size
            save()
            at = 0
            log.info("Uploading part %s of %s to YouTube (%s – %s, %s)", label, media.name,
                     hms(edges[i - 1] - split["start"]), hms(edges[i] - split["start"]), cfg.yt_privacy)
        try:
            return stream_part(cfg, split, i, media, sess, at, expect, progress, save)
        except Restart as e:
            log.warning("YouTube upload of part %s of %s starts over: %s", label, media.name, e)
            part.pop("session", None)
            save()
    raise UploadError(f"the upload of part {label} of {media.name} had to start over too often")


def measure_part(split: dict, i: int, media: Path, progress) -> None:
    """For a YouTube that wants to know the size before the upload: make part i once and keep its size
    and hash (read only, nothing written)."""
    part, n = split["parts"][i - 1], len(split["parts"])
    label = f"{i}/{n}"
    edges = [None, *split["bounds"], None]
    expect = max(1, int(split["of"][1] / n))
    h = hashlib.sha256()
    try:
        with PartStream(media, split["streams"], edges[i - 1], edges[i], split["start"]) as ps:
            while data := ps.read(1 << 20):
                check_stop()
                h.update(data)
                progress(min(ps.size, expect), expect, phase="preparing", part=label)
            packets = ps.check(label)
    except Interrupted:
        check_stop()
        raise UploadError(f"ffmpeg was stopped while reading part {label} of {media.name}") from None
    except (OSError, ValueError) as e:
        raise UploadError(f"could not make part {label} of {media.name}: {e}") from None
    part.update(size=ps.size, sha=h.hexdigest(), packets=dict(packets))


def stream_part(cfg: Config, split: dict, i: int, media: Path, sess: dict, at: int, expect: int, progress,
                save) -> str:
    """Make part i with ffmpeg and upload it from where YouTube has it (at). Raises Restart if what ffmpeg
    makes now is not what was sent before."""
    part, n = split["parts"][i - 1], len(split["parts"])
    label = f"{i}/{n}"
    edges = [None, *split["bounds"], None]
    total = sess.get("total")  # the size, once known

    def report(done, _total=None):
        progress(min(done, expect), expect, phase="uploading", part=label)

    try:
        with PartStream(media, split["streams"], edges[i - 1], edges[i], split["start"]) as ps:
            buf, base, h, eof = bytearray(), 0, hashlib.sha256(), False  # buf holds the bytes from base on

            def fill(want: int) -> None:
                nonlocal eof
                while not eof and len(buf) < want:
                    check_stop()
                    data = ps.read(1 << 20)
                    if data:
                        buf.extend(data)
                    else:
                        eof = True

            def advance(to: int) -> None:  # YouTube has everything up to `to`
                nonlocal base
                while base < to:
                    fill(min(to - base, CHUNK))
                    if not buf:
                        raise Restart("the part came out shorter than before")
                    k = min(len(buf), to - base)
                    h.update(buf[:k])
                    del buf[:k]
                    base += k
                    report(base)

            def prefix_sha(end: int) -> str:
                x = h.copy()
                x.update(buf[:end - base])
                return x.hexdigest()

            advance(at)
            if sess["sent"] > base:  # make sure that YouTube's bytes and the next ones fit together
                fill(sess["sent"] - base)
                if base + len(buf) < sess["sent"] or prefix_sha(sess["sent"]) != sess["sha"]:
                    raise Restart("ffmpeg does not make the same bytes as before (was it updated?)")
            elif prefix_sha(base) != sess["sha"]:
                raise Restart("ffmpeg does not make the same bytes as before (was it updated?)")
            tries, last = 0, ""
            while True:
                check_stop()
                fill(CHUNK + 1)
                final = eof and len(buf) <= CHUNK
                size = len(buf) if final else CHUNK
                if final:  # only the last bytes make it a video: check the part first
                    packets = ps.check(label)
                    if size == 0:
                        raise Restart("the part came out shorter than before")
                    if i == n:
                        got = Counter()
                        for p in split["parts"][:-1]:
                            got.update(p.get("packets") or {})
                        got.update(packets)
                        if dict(got) != split["totals"]:
                            raise ValueError(f"the parts have {dict(got)} packets, but {media.name} has "
                                             f"{split['totals']}")
                    if part.get("sha") and prefix_sha(base + size) != part["sha"]:
                        raise Restart("ffmpeg does not make the same bytes as when the size was measured")
                    if total is not None and base + size != total:
                        raise Restart("the part does not have the size it was measured to have")
                    total = sess["total"] = base + size
                    part["packets"] = dict(packets)
                if base + size > sess["sent"]:
                    sess.update(sent=base + size, sha=prefix_sha(base + size))
                save()
                try:
                    r = api(cfg, "PUT", sess["url"], data=_Chunk(io.BytesIO(bytes(buf[:size])), size, base, expect, report),
                            timeout=(30, 600), retry_auth=False, headers={
                                "Content-Length": str(size),
                                "Content-Range": f"bytes {base}-{base + size - 1}/{'*' if total is None else total}"})
                    try:
                        result = session_answer(r)
                    except UploadError as e:
                        if total is None and base == 0 and 400 <= r.status_code < 500 and r.status_code not in (401, 403):
                            split["known_size"] = True  # the next try measures each part first
                            part.pop("session", None)
                            raise UploadError(f"YouTube did not take an upload of unknown size ({e}); each part "
                                              "is read once more first to learn its size") from None
                        raise
                    if isinstance(result, dict):
                        return finished(part, save, result, media, label=label)["video_id"]
                    if result is None:
                        raise Restart("the YouTube upload session expired")
                    if result < base:
                        raise Restart("YouTube lost part of what it had")
                    if result > base:
                        tries = 0
                    advance(result)
                    continue
                except requests.RequestException as e:
                    last = repr(e)
                check_stop()
                tries += 1
                if tries >= UPLOAD_TRIES:
                    raise UploadError(f"YouTube upload of part {label} failed: {last}")
                wait = 30 * tries
                log.warning("YouTube upload of part %s of %s failed (%s), retrying in %ds", label, media.name,
                            last, wait)
                util.pause(wait)
                try:
                    result = query_session(cfg, sess["url"], total)
                except requests.RequestException as e:
                    check_stop()
                    last = repr(e)
                    continue
                if isinstance(result, dict):
                    return finished(part, save, result, media, label=label)["video_id"]
                if result is None:
                    raise Restart("the YouTube upload session expired")
                if result < base:
                    raise Restart("YouTube lost part of what it had")
                advance(result)
    except Interrupted:
        check_stop()
        raise UploadError(f"ffmpeg was stopped while making part {label} of {media.name}") from None
    except (OSError, ValueError) as e:
        raise UploadError(f"part {label} of {media.name} is not right, so it was not made into a video: {e}") from None


def upload_file(cfg: Config, job: dict, state: dict, media: Path, progress, save) -> dict:
    """Upload one file as a new video, or carry on with the upload started earlier."""
    st = media.stat()
    size, of = st.st_size, [media.name, st.st_size, st.st_mtime_ns]
    sess = state.get("session")
    at = None
    check_stop()
    if sess and sess.get("of") == of and time.time() - sess.get("created", 0) < SESSION_MAX_AGE:
        try:
            at = query_session(cfg, sess["url"], size)
        except requests.RequestException as e:
            check_stop()
            raise UploadError(f"could not check the earlier upload: {e!r}") from None
        if isinstance(at, dict):
            return finished(state, save, at, media, resumed=True)
        if at is not None:
            log.info("Resuming YouTube upload of %s at %s of %s", media.name, human(at), human(size))
    if at is None:
        check_stop()
        url = start_session(cfg, job, media, size)
        state["session"] = {"url": url, "of": of, "created": time.time()}
        save()
        at = 0
        log.info("Uploading %s to YouTube (%s, %s)", media.name, human(size), cfg.yt_privacy)
    url = state["session"]["url"]
    tries, last = 0, ""
    with open(media, "rb") as f:
        while True:
            check_stop()
            try:
                f.seek(at)
                n = min(CHUNK, size - at)
                r = api(cfg, "PUT", url, data=_Chunk(f, n, at, size, progress), timeout=(30, 600), retry_auth=False, headers={
                    "Content-Length": str(n), "Content-Range": f"bytes {at}-{at + n - 1}/{size}"})
                result = session_answer(r)
                if isinstance(result, dict):
                    return finished(state, save, result, media)
                if result is None:
                    state.pop("session", None)
                    save()
                    raise UploadError("the YouTube upload session expired; starting over next time")
                if result > at:
                    tries = 0
                at = result
                continue
            except requests.RequestException as e:
                last = repr(e)
            check_stop()  # if twrec began stopping during a failed request, give up rather than failing the job
            tries += 1
            if tries >= UPLOAD_TRIES:
                raise UploadError(f"YouTube upload failed: {last}")
            wait = 30 * tries
            log.warning("YouTube upload of %s failed (%s), retrying in %ds", media.name, last, wait)
            util.pause(wait)
            try:
                result = query_session(cfg, url, size)
            except requests.RequestException as e:
                check_stop()
                last = repr(e)
                continue
            if isinstance(result, dict):
                return finished(state, save, result, media)
            if result is None:
                state.pop("session", None)
                save()
                raise UploadError("the YouTube upload session expired; starting over next time")
            at = result


def finished(state: dict, save, video: dict, media: Path, resumed: bool = False, label: str = "") -> dict:
    vid = video.get("id")
    if not vid:
        raise UploadError(f"YouTube did not return a video id: {str(video)[:200]}")
    state.pop("session", None)
    log.info("Upload complete%s: https://youtu.be/%s (%s%s)", " (it had finished before)" if resumed else "",
             vid, media.name, f", part {label}" if label else "")
    return {"video_id": vid}


# ───────────────────────── As an upload target ─────────────────────────


def problem(cfg: Config) -> str | None:
    """Why nothing can be uploaded to YouTube right now, or None."""
    if not (cfg.yt_client_id and cfg.yt_client_secret):
        return "client_id/client_secret not set in [youtube]"
    tok = read_token(cfg)
    if not tok or not tok.get("refresh_token"):
        return "not authorized yet (run `twrec auth youtube`)"
    return None


def verify(cfg: Config, info: dict):
    """"ok" once YouTube processed the video (every part of it), "pending" while it is processing, None
    if the lookup failed, ("problem", why) if it never will be (re-uploading would not help, e.g. a
    rejected duplicate)."""
    ids = videos(info)
    durations = info.get("durations")  # of the parts of a file that was too long for one video
    try:
        r = api(cfg, "GET", f"{API}/videos", params={"part": "status,contentDetails" if durations else "status",
                                                      "id": ",".join(ids)}, timeout=30)
        body = r.json()
    except (requests.RequestException, UploadError, ValueError) as e:
        log.warning("Could not check YouTube video %s: %s; will retry", ids[0], e)
        return None
    if r.status_code != 200:
        log.warning("Could not check YouTube video %s: %s; will retry", ids[0], api_error(r))
        return None
    found = {item.get("id"): item for item in body.get("items") or []}
    pending = False
    for i, vid in enumerate(ids, 1):
        which = f"part {i}/{len(ids)} ({vid}): " if len(ids) > 1 else ""
        if vid not in found:
            return ("problem", f"YouTube: {which}no longer has the video (deleted?)")
        status = found[vid].get("status", {})
        up = status.get("uploadStatus")
        if up == "processed":
            continue
        if up in ("uploaded", None):
            pending = True
            continue
        why = status.get("failureReason") or status.get("rejectionReason") or ""
        return ("problem", f"YouTube: {which}{up}{f' ({why})' if why else ''}")
    if pending:
        return "pending"
    for i, (vid, want) in enumerate(zip(ids, durations or []), 1):
        got = iso_duration(found[vid].get("contentDetails", {}).get("duration", ""))
        if got is None:
            return None if found[vid].get("contentDetails") is None else (
                "problem", f"YouTube: part {i}/{len(ids)} ({vid}): cannot tell how long it is")
        if abs(got - want) > DURATION_SLACK[0] + DURATION_SLACK[1] * want:
            return ("problem", f"YouTube: part {i}/{len(ids)} ({vid}) is {hms(got)} long, but should be {hms(want)}")
    log.info("Processed on YouTube: %s", " ".join(links(info)))
    return "ok"


def iso_duration(s: str) -> float | None:
    """'PT6H0M2S' (as YouTube gives a video's length) -> seconds."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?", s or "")
    if not m or not any(m.groups()) and s != "P0D":
        return None
    d, h, mi, se = m.groups()
    return int(d or 0) * 86400 + int(h or 0) * 3600 + int(mi or 0) * 60 + float(se or 0)


def videos(info: dict) -> list[str]:
    """The video ids of an upload: one, or one per part of a file that was too long for one video."""
    return list(info.get("videos") or [info["video_id"]])


def link(info: dict) -> str:
    return f"https://youtu.be/{info['video_id']}"


def links(info: dict) -> list[str]:
    return [f"https://youtu.be/{v}" for v in videos(info)]


def housekeeping(cfg: Config, force: bool = False) -> None:
    pass
