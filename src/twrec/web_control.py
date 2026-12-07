"""Authentication, CSRF protection, rate limiting, activity log and control actions for the web UI."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from .config import (
    MASTER,
    SWITCHES,
    TARGET_LABELS,
    Config,
    add_channels,
    parse_login,
    read_channel_opts,
    remove_channels,
    set_channel_upload,
)
from .jobs import (
    Interrupted,
    candidate_mp4s,
    delete_entries,
    list_jobs,
    local_files,
    resolve_job,
    retry_job,
)
from .util import Stopped, read_jsonl
from .youtube import OAuthFlow, write_private

log = logging.getLogger("twrec")

COOKIE_NAME = "twrec_session"
SESSION_TTL = 12 * 3600
REMEMBER_TTL = 30 * 86400
LOGIN_LINK_TTL = 15 * 60
MAX_LOGIN_FAILURES = 5
LOCKOUT_SECONDS = 10 * 60
OAUTH_TTL = 10 * 60
MAX_BODY_BYTES = 64 * 1024

SWITCH_LABELS = {MASTER: "upload", **TARGET_LABELS}
SAFE_LOGIN_RE = re.compile(r"^[a-z0-9_]{1,25}$")


# ───────────────────────── Token file ─────────────────────────


def read_web_token(cfg: Config) -> str | None:
    try:
        tok = cfg.web_token_file.read_text("utf-8").strip()
        return tok or None
    except OSError:
        return None


def rotate_web_token(cfg: Config) -> str:
    """Generate a new 32-byte control token and write it with 0600 permissions."""
    tok = secrets.token_urlsafe(32)
    write_private(cfg.web_token_file, tok + "\n")
    return tok


def ensure_web_token(cfg: Config) -> str:
    """Return the existing web control token, creating one if it does not exist yet."""
    return read_web_token(cfg) or rotate_web_token(cfg)


# ───────────────────────── Validation helpers ─────────────────────────


def _norm_netloc(netloc: str, scheme: str) -> str:
    netloc = netloc.strip().lower()
    if scheme == "http" and netloc.endswith(":80"):
        return netloc[:-3]
    if scheme == "https" and netloc.endswith(":443"):
        return netloc[:-4]
    return netloc


def check_same_origin(host: str | None, origin: str | None, referer: str | None) -> bool:
    """Verify Origin (or Referer fallback) matches Host. Rejects missing Origin/Referer on mutations."""
    if not host:
        return False
    src = origin or referer
    if not src:
        return False
    parsed = urlparse(src)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    return _norm_netloc(parsed.netloc, parsed.scheme) == _norm_netloc(host, parsed.scheme)


def valid_file_ref(login, name) -> tuple[str, str] | None:
    """Validate a (channel login, bare filename) pair. Rejects paths, slashes and traversal."""
    if not isinstance(login, str) or not isinstance(name, str):
        return None
    login = login.strip().lower()
    if not SAFE_LOGIN_RE.fullmatch(login):
        return None
    if not name or "/" in name or "\\" in name or "\0" in name or name in (".", "..") or Path(name).name != name:
        return None
    return login, name


# ───────────────────────── WebControl ─────────────────────────


class WebControl:
    """State and actions for control mode: sessions, brute-force protection, activity log, OAuth."""

    def __init__(self, cfg: Config, enabled: bool):
        self.cfg = cfg
        self.enabled = enabled
        self.public_view = True if not enabled else cfg.web_public_view
        self._lock = threading.Lock()
        self._activity_lock = threading.Lock()
        self._revoked: dict[str, int] = {}  # sid -> exp
        self._login_codes: dict[str, float] = {}  # code -> exp
        self._failures: dict[str, tuple[int, float]] = {}  # ip -> (count, locked_until)
        self._resolving: set[Path] = set()
        self._yt_flow_id: str | None = None
        self._yt_flow: OAuthFlow | None = None
        if self.enabled:
            ensure_web_token(cfg)

    # ── Sessions & one-time sign-in link ──

    def mint_login_code(self) -> str:
        """Create a single-use startup sign-in code valid for LOGIN_LINK_TTL seconds."""
        code = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            self._login_codes = {k: v for k, v in self._login_codes.items() if v > now}
            self._login_codes[code] = now + LOGIN_LINK_TTL
        return code

    def consume_login_code(self, code: str) -> bool:
        if not self.enabled or not code:
            return False
        now = time.time()
        with self._lock:
            self._login_codes = {k: v for k, v in self._login_codes.items() if v > now}
            for stored in list(self._login_codes):
                if hmac.compare_digest(stored, code):
                    del self._login_codes[stored]
                    return True
        return False

    def create_session(self, remember: bool = False) -> tuple[str, dict, int | None]:
        """Create a signed session cookie value. Returns (cookie_value, session_dict, max_age)."""
        token = ensure_web_token(self.cfg)
        sid = secrets.token_urlsafe(12)
        ttl = REMEMBER_TTL if remember else SESSION_TTL
        exp = int(time.time() + ttl)
        csrf = secrets.token_urlsafe(24)
        payload = f"{sid}.{exp}.{csrf}"
        sig = hmac.new(token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}", {"sid": sid, "exp": exp, "csrf": csrf}, (REMEMBER_TTL if remember else None)

    def verify_session(self, cookie_val: str | None) -> dict | None:
        if not self.enabled or not cookie_val:
            return None
        parts = cookie_val.split(".")
        if len(parts) != 4:
            return None
        sid, exp_s, csrf, sig = parts
        try:
            exp = int(exp_s)
        except ValueError:
            return None
        if exp <= time.time():
            return None
        token = read_web_token(self.cfg)
        if not token:
            return None
        payload = f"{sid}.{exp_s}.{csrf}"
        expected = hmac.new(token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        with self._lock:
            if sid in self._revoked:
                return None
        return {"sid": sid, "exp": exp, "csrf": csrf}

    def revoke_session(self, session: dict) -> None:
        now = time.time()
        with self._lock:
            self._revoked = {k: v for k, v in self._revoked.items() if v > now}
            self._revoked[session["sid"]] = session["exp"]

    # ── Brute-force protection ──

    def check_rate_limit(self, ip: str) -> int:
        now = time.time()
        with self._lock:
            count, until = self._failures.get(ip, (0, 0.0))
            if until > now:
                return max(1, int(until - now))
            if until and until <= now:
                self._failures.pop(ip, None)
        return 0

    def verify_login_token(self, ip: str, candidate: str) -> tuple[bool, int, str]:
        """Check candidate token with constant-time compare and per-IP lockout.
        Returns (ok, retry_after_sec, message)."""
        wait = self.check_rate_limit(ip)
        if wait:
            mins = max(1, (wait + 59) // 60)
            return False, wait, f"Too many failed attempts; try again in {mins} min"
        expected = read_web_token(self.cfg)
        if expected and isinstance(candidate, str) and hmac.compare_digest(candidate.strip(), expected):
            with self._lock:
                self._failures.pop(ip, None)
            return True, 0, "Signed in"
        now = time.time()
        with self._lock:
            count, _ = self._failures.get(ip, (0, 0.0))
            count += 1
            if count >= MAX_LOGIN_FAILURES:
                self._failures[ip] = (0, now + LOCKOUT_SECONDS)
                wait = LOCKOUT_SECONDS
            else:
                self._failures[ip] = (count, 0.0)
                wait = 0
        if wait:
            log.warning("Web [%s] login locked out for %d min after %d failed attempts",
                        ip, LOCKOUT_SECONDS // 60, MAX_LOGIN_FAILURES)
            return False, wait, f"Too many failed attempts; try again in {LOCKOUT_SECONDS // 60} min"
        return False, 0, "Invalid token"

    # ── Activity log ──

    def log_action(self, ip: str, action: str, ok: bool, result: str) -> None:
        entry = {"time": time.time(), "ip": ip, "action": action, "ok": ok, "result": result}
        with self._activity_lock:
            try:
                with open(self.cfg.actions_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError as e:
                log.warning("Failed to write actions.jsonl: %s", e)
        if ok:
            log.info("Web [%s] %s -> %s", ip, action, result)
        else:
            log.warning("Web [%s] %s -> %s", ip, action, result)

    def recent_activity(self, limit: int = 100) -> list[dict]:
        return list(reversed(read_jsonl(self.cfg.actions_file, limit)))

    # ── Control actions ──

    def action_add_channels(self, ip: str, data: dict) -> tuple[int, dict]:
        raw = data.get("channels")
        if isinstance(raw, str):
            raw = raw.split()
        if not isinstance(raw, list) or not raw or len(raw) > 50 or not all(isinstance(x, str) for x in raw):
            return 400, {"ok": False, "message": "Provide one or more channel logins, Twitch URLs or Douyin rooms (douyin:<room number> or URL)"}
        off_raw = data.get("off") or []
        if not isinstance(off_raw, list) or not all(isinstance(x, str) and x in SWITCHES for x in off_raw):
            return 400, {"ok": False, "message": f"Invalid switch in off (allowed: {', '.join(SWITCHES)})"}
        off = set(off_raw)
        added, already, invalid = add_channels(self.cfg.channels_file, raw, off)
        if not added:
            parts = []
            if invalid:
                parts.append("invalid: " + ", ".join(invalid))
            if already:
                parts.append("already listed: " + ", ".join(already))
            msg = "Nothing added (" + "; ".join(parts) + ")" if parts else "Nothing added"
            return 400, {"ok": False, "message": msg, "added": [], "already": already, "invalid": invalid}
        note = " (" + ", ".join(f"{SWITCH_LABELS[s]} off" for s in SWITCHES if s in off) + ")" if off else ""
        action = f"Add channel: {', '.join(added)}{note}"
        result = "added"
        self.log_action(ip, action, True, result)
        extra = []
        if already:
            extra.append("already listed: " + ", ".join(already))
        if invalid:
            extra.append("invalid: " + ", ".join(invalid))
        msg = f"Added {', '.join(added)}{note}" + (f" ({'; '.join(extra)})" if extra else "")
        return 200, {"ok": True, "message": msg, "added": added, "already": already, "invalid": invalid}

    def action_remove_channel(self, ip: str, data: dict) -> tuple[int, dict]:
        raw = data.get("channel")
        if not isinstance(raw, str) or not (login := parse_login(raw)):
            return 400, {"ok": False, "message": "Invalid channel name"}
        removed = remove_channels(self.cfg.channels_file, [login])
        if not removed:
            return 404, {"ok": False, "message": f"Channel not in list: {login}"}
        self.log_action(ip, f"Remove channel: {login}", True, "removed")
        return 200, {"ok": True, "message": f"Removed {login} (recordings in progress are not interrupted)"}

    def action_switch_channel(self, ip: str, data: dict) -> tuple[int, dict]:
        raw_ch = data.get("channel")
        switch = data.get("switch")
        on = data.get("on")
        if not isinstance(raw_ch, str) or not (login := parse_login(raw_ch)):
            return 400, {"ok": False, "message": "Invalid channel name"}
        if switch not in SWITCHES or not isinstance(on, bool):
            return 400, {"ok": False, "message": f"Expected switch in {SWITCHES} and boolean on"}
        opts = read_channel_opts(self.cfg.channels_file)
        if login not in opts:
            return 404, {"ok": False, "message": f"Channel not in list: {login}"}
        changed = set_channel_upload(self.cfg.channels_file, {login}, on, switch)
        new_opts = read_channel_opts(self.cfg.channels_file)
        dest = [TARGET_LABELS[t] for t in self.cfg.channel_targets(login, new_opts)]
        dest_str = ", ".join(dest) or "nowhere"
        label = SWITCH_LABELS[switch]
        state_word = "on" if on else "off"
        action = f"{login}: {label} {state_word}"
        if changed:
            self.log_action(ip, action, True, "done")
        msg = f"{action} · uploads to: {dest_str}"
        return 200, {"ok": True, "message": msg, "changed": bool(changed), "uploads_to": dest}

    def action_retry_files(self, ip: str, data: dict) -> tuple[int, dict]:
        if data.get("all_failed") is True:
            retried_files = []
            busy = 0
            for path, job in list_jobs(self.cfg):
                if job.get("status") == "attention":
                    continue
                try:
                    tgts = retry_job(self.cfg, path)
                except ValueError:
                    busy += 1
                    continue
                if tgts:
                    retried_files.append((job.get("file") or path.name, tgts))
            if not retried_files:
                msg = "No failed uploads to retry" + (f" ({busy} busy)" if busy else "")
                return 200, {"ok": True, "message": msg, "retried": 0}
            names = ", ".join(f"{fn} ({', '.join(TARGET_LABELS.get(t, t) for t in tgts)})"
                              for fn, tgts in retried_files[:3])
            if len(retried_files) > 3:
                names += f" +{len(retried_files) - 3} more"
            self.log_action(ip, f"Retry all failed: {names}", True, "queued for the watcher")
            return 200, {
                "ok": True,
                "message": f"Queued {len(retried_files)} failed file(s) for immediate retry",
                "retried": len(retried_files),
            }

        ref = valid_file_ref(data.get("login"), data.get("file"))
        if not ref:
            return 400, {"ok": False, "message": "Expected {login, file} or {all_failed: true}"}
        login, filename = ref
        match = None
        for path, job in list_jobs(self.cfg):
            j_login = job.get("login") or path.parent.name
            if j_login == login and job.get("file") == filename:
                match = path
                break
        if match is None:
            return 404, {"ok": False, "message": f"Job not found: {filename}"}
        try:
            tgts = retry_job(self.cfg, match)
        except ValueError as e:
            return 409, {"ok": False, "message": str(e)}
        if not tgts:
            return 200, {"ok": True, "message": f"{filename} has no failed targets to retry", "retried": 0}
        labels = ", ".join(TARGET_LABELS.get(t, t) for t in tgts)
        self.log_action(ip, f"Retry now: {filename} ({labels})", True, "queued for the watcher")
        return 200, {"ok": True, "message": f"Queued {filename} ({labels}) for immediate retry", "retried": 1}

    def action_delete_files(self, ip: str, data: dict) -> tuple[int, dict]:
        raw_files = data.get("files")
        if not isinstance(raw_files, list) or not raw_files or len(raw_files) > 500:
            return 400, {"ok": False, "message": "Select one or more files to delete"}
        want: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for item in raw_files:
            if not isinstance(item, dict):
                return 400, {"ok": False, "message": "Each file must be {login, file}"}
            ref = valid_file_ref(item.get("login"), item.get("file"))
            if not ref:
                return 400, {"ok": False, "message": "Invalid file reference"}
            if ref not in seen:
                seen.add(ref)
                want.append(ref)

        by_key = {(e["login"], e["path"].name): e for e in local_files(self.cfg)}
        entries = []
        missing = []
        for ref in want:
            if ref in by_key:
                entries.append(by_key[ref])
            else:
                missing.append(ref[1])
        if not entries:
            return 404, {"ok": False, "message": "None of the selected files exist on disk"}

        unuploaded = [e for e in entries if e["job"] and e["status"] != "missing"]
        if unuploaded and not bool(data.get("confirm_unuploaded")):
            return 400, {
                "ok": False,
                "message": "Confirmation required to delete files that are not uploaded everywhere yet",
                "unuploaded": [e["path"].name for e in unuploaded],
            }

        deleted, skipped = delete_entries(self.cfg, entries)
        del_names = [e["path"].name for e in deleted]
        skip_list = [{"file": e["path"].name, "reason": err} for e, err in skipped]

        if del_names:
            summary = del_names[0] if len(del_names) == 1 else f"{len(del_names)} files ({', '.join(del_names[:3])}" + (
                f" +{len(del_names) - 3} more)" if len(del_names) > 3 else ")")
            res = "deleted" if not skip_list else f"deleted {len(del_names)}, skipped {len(skip_list)}"
            self.log_action(ip, f"Delete: {summary}", True, res)
        else:
            self.log_action(ip, f"Delete: {want[0][1]}", False, f"skipped ({skip_list[0]['reason']})" if skip_list else "nothing deleted")

        parts = []
        if del_names:
            parts.append(f"Deleted {len(del_names)} local file{'s' if len(del_names) != 1 else ''}")
        if skip_list:
            parts.append(f"skipped {len(skip_list)} busy")
        if missing:
            parts.append(f"{len(missing)} already gone")
        ok = bool(del_names)
        status = 200 if ok else 409
        return status, {
            "ok": ok,
            "message": "; ".join(parts) or "Nothing deleted",
            "deleted": del_names,
            "skipped": skip_list,
        }

    def action_resolve_file(self, ip: str, data: dict) -> tuple[int, dict]:
        ref = valid_file_ref(data.get("login"), data.get("file"))
        how = data.get("how")
        if not ref or how not in ("retry", "upload_ts", "use"):
            return 400, {"ok": False, "message": "Expected {login, file, how: retry|upload_ts|use}"}
        login, filename = ref
        entry = next(
            (e for e in local_files(self.cfg)
             if e["login"] == login and e["path"].name == filename
             and e["job"] and e["job"].get("status") == "attention"),
            None,
        )
        if entry is None:
            return 404, {"ok": False, "message": f"No file needing attention matches {filename}"}

        if how == "upload_ts":
            try:
                media = resolve_job(self.cfg, entry["job_path"], upload_ts=True)
            except (OSError, ValueError, LookupError, Interrupted, Stopped) as e:
                self.log_action(ip, f"Resolve (upload .ts): {filename}", False, str(e))
                return 409, {"ok": False, "message": str(e)}
            self.log_action(ip, f"Resolve (upload .ts): {filename}", True, "queued")
            return 200, {"ok": True, "message": f"{media.name} will be uploaded as .ts"}

        if how == "use":
            mp4_name = data.get("mp4")
            if not valid_file_ref(login, mp4_name):
                return 400, {"ok": False, "message": "Select an existing .mp4 file from the channel folder"}
            cand = next((c for c in candidate_mp4s(self.cfg, entry) if c["file"] == mp4_name), None)
            if cand is None:
                return 400, {"ok": False, "message": f"{mp4_name} is not an available local .mp4 in recordings/{login}/"}
            try:
                media = resolve_job(self.cfg, entry["job_path"], mp4=cand["path"])
            except (OSError, ValueError, LookupError, Interrupted, Stopped) as e:
                self.log_action(ip, f"Resolve (use {mp4_name}): {filename}", False, str(e))
                return 400, {"ok": False, "message": str(e)}
            self.log_action(ip, f"Resolve (use {mp4_name}): {filename}", True, f"using {media.name}")
            return 200, {
                "ok": True,
                "message": f"Resolved: using {media.name} (original {filename} is kept)",
            }

        # how == "retry": run remux in a background thread
        if not self.cfg.remux_mp4:
            return 400, {"ok": False, "message": "remux_mp4 is off in config.toml, so it would not be remuxed"}
        if not entry["path"].exists():
            return 404, {"ok": False, "message": f"{filename} is missing"}
        job_path = entry["job_path"]
        with self._lock:
            if job_path in self._resolving:
                return 409, {"ok": False, "message": f"{filename} is already being remuxed"}
            self._resolving.add(job_path)

        def run_bg():
            try:
                media = resolve_job(self.cfg, job_path)
                self.log_action(ip, f"Resolve (remux again): {filename}", True, f"remuxed to {media.name}")
            except Stopped:
                self.log_action(ip, f"Resolve (remux again): {filename}", False, "stopped")
            except (OSError, ValueError, LookupError, Interrupted) as e:
                self.log_action(ip, f"Resolve (remux again): {filename}", False, f"still needs attention: {e}")
            except Exception as e:
                log.exception("Background resolve failed for %s", filename)
                self.log_action(ip, f"Resolve (remux again): {filename}", False, str(e))
            finally:
                with self._lock:
                    self._resolving.discard(job_path)

        threading.Thread(target=run_bg, daemon=True, name=f"resolve-{filename}").start()
        return 200, {
            "ok": True,
            "background": True,
            "message": f"Remuxing {filename} in the background; check Activity for the result",
        }

    # ── YouTube OAuth ──

    def _prune_yt_flow_locked(self) -> None:
        if self._yt_flow is not None and time.monotonic() - self._yt_flow.created > OAUTH_TTL:
            flow = self._yt_flow
            self._yt_flow = None
            self._yt_flow_id = None
            threading.Thread(target=flow.cancel, daemon=True).start()

    def action_yt_start(self, ip: str) -> tuple[int, dict]:
        def on_done(flow: OAuthFlow):
            self.log_action(ip, "Authorize YouTube", flow.status == "done", flow.message or flow.status)

        try:
            flow = OAuthFlow(self.cfg, port=0, auto_exchange=True, on_done=on_done)
        except ValueError as e:
            return 400, {"ok": False, "message": str(e)}
        except OSError as e:
            return 500, {"ok": False, "message": f"Could not start local OAuth callback listener: {e}"}

        flow_id = secrets.token_urlsafe(12)
        old = None
        with self._lock:
            old = self._yt_flow
            self._yt_flow = flow
            self._yt_flow_id = flow_id
        if old is not None:
            old.cancel()
        return 200, {
            "ok": True,
            "flow_id": flow_id,
            "auth_url": flow.auth_url,
            "redirect_uri": flow.redirect_uri,
            "message": "Authorization started",
        }

    def action_yt_status(self, flow_id: str | None = None) -> tuple[int, dict]:
        with self._lock:
            self._prune_yt_flow_locked()
            flow = self._yt_flow
            fid = self._yt_flow_id
        if flow is None or (flow_id and flow_id != fid):
            return 200, {"ok": True, "status": "none", "message": ""}
        return 200, {
            "ok": True,
            "flow_id": fid,
            "status": flow.status,
            "message": flow.message,
            "channel_title": flow.channel.get("channel_title", ""),
        }

    def action_yt_finish(self, ip: str, data: dict) -> tuple[int, dict]:
        url_str = data.get("url")
        flow_id = data.get("flow_id")
        if not isinstance(url_str, str) or not url_str.strip():
            return 400, {"ok": False, "message": "Paste the redirect URL from your browser"}
        with self._lock:
            self._prune_yt_flow_locked()
            flow = self._yt_flow
            fid = self._yt_flow_id
        if flow is None or (flow_id and flow_id != fid):
            return 409, {"ok": False, "message": "No active authorization session; start again"}
        try:
            channel = flow.finish_url(url_str)
        except ValueError as e:
            self.log_action(ip, "Authorize YouTube", False, str(e))
            return 400, {"ok": False, "message": str(e)}
        self.log_action(ip, "Authorize YouTube", True, flow.message)
        return 200, {
            "ok": True,
            "message": flow.message,
            "channel_title": channel.get("channel_title", ""),
        }

    def action_yt_cancel(self, data: dict) -> tuple[int, dict]:
        flow_id = data.get("flow_id")
        old = None
        with self._lock:
            if self._yt_flow is not None and (not flow_id or flow_id == self._yt_flow_id):
                old = self._yt_flow
                self._yt_flow = None
                self._yt_flow_id = None
        if old is not None:
            old.cancel()
        return 200, {"ok": True, "message": "Cancelled"}

    def close(self) -> None:
        old = None
        with self._lock:
            old = self._yt_flow
            self._yt_flow = None
            self._yt_flow_id = None
        if old is not None:
            old.cancel()
