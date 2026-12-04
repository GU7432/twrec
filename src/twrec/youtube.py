"""YouTube as an upload target: OAuth, resumable uploads via the YouTube Data API v3, and checking
that YouTube processed the video.

Plain requests, like ia.py: the API needs only a few calls. The upload uses the resumable protocol
in chunks, and the session URL is kept in the job, so after a network error or a restart the upload
carries on where it was instead of starting over or creating a second video.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import select
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo

import requests

from . import util
from .config import Config, part_vars
from .util import UploadError, check_stop, human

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


def video_body(cfg: Config, job: dict) -> dict:
    """The video resource for videos.insert, from the [youtube] templates, within YouTube's limits."""
    v = part_vars(job)
    title = " ".join(clean(cfg.yt_title.format(**v)).split())[:100].strip() or f"{v['login']} {v['date']}"
    desc = clean(cfg.yt_description.format(**v)).encode()[:5000].decode("utf-8", "ignore")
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


def start_session(cfg: Config, job: dict, media: Path, size: int) -> str:
    ctype = "video/mp4" if media.suffix == ".mp4" else "video/mp2t" if media.suffix == ".ts" else "video/*"
    body = video_body(cfg, job)
    r = api(cfg, "POST", UPLOAD_URL, params={
        "uploadType": "resumable", "part": ",".join(body), "notifySubscribers": str(cfg.yt_notify).lower()},
        headers={"Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": ctype},
        data=json.dumps(body).encode(), timeout=60)
    if r.status_code != 200 or not r.headers.get("Location"):
        raise api_error(r, "could not start the upload: ")
    return r.headers["Location"]


def query_session(cfg: Config, url: str, size: int):
    """Where a resumable upload stands: the number of bytes YouTube has, the video resource if it is
    complete, or None if the session is gone."""
    r = api(cfg, "PUT", url, headers={"Content-Range": f"bytes */{size}", "Content-Length": "0"}, timeout=60)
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


def upload(cfg: Config, job: dict, state: dict, media: Path, progress, save) -> dict:
    """Upload a job's media file as a new video, or carry on with the upload started earlier; returns
    what to keep about it. save() writes the job, which keeps the upload session in state."""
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


def finished(state: dict, save, video: dict, media: Path, resumed: bool = False) -> dict:
    vid = video.get("id")
    if not vid:
        raise UploadError(f"YouTube did not return a video id: {str(video)[:200]}")
    state.pop("session", None)
    log.info("Upload complete%s: https://youtu.be/%s (%s)", " (it had finished before)" if resumed else "",
             vid, media.name)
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
    """"ok" once YouTube processed the video, "pending" while it is processing, None if the lookup
    failed, ("problem", why) if it never will be (re-uploading would not help, e.g. a rejected duplicate)."""
    try:
        r = api(cfg, "GET", f"{API}/videos", params={"part": "status", "id": info["video_id"]}, timeout=30)
        body = r.json()
    except (requests.RequestException, UploadError, ValueError) as e:
        log.warning("Could not check YouTube video %s: %s; will retry", info["video_id"], e)
        return None
    if r.status_code != 200:
        log.warning("Could not check YouTube video %s: %s; will retry", info["video_id"], api_error(r))
        return None
    items = body.get("items") or []
    if not items:
        return ("problem", "YouTube no longer has the video (deleted?)")
    status = items[0].get("status", {})
    up = status.get("uploadStatus")
    if up == "processed":
        log.info("Processed on YouTube: https://youtu.be/%s", info["video_id"])
        return "ok"
    if up in ("uploaded", None):
        return "pending"
    why = status.get("failureReason") or status.get("rejectionReason") or ""
    return ("problem", f"YouTube: {up}{f' ({why})' if why else ''}")


def link(info: dict) -> str:
    return f"https://youtu.be/{info['video_id']}"


def housekeeping(cfg: Config, force: bool = False) -> None:
    pass
