"""The status page (HTTP server, JSON API, and optional authenticated control mode)."""

# Read-only by default: only reads state.json / verify.json / derive.json / job sidecars /
# history.jsonl / uploaded.jsonl and file sizes; never touches recordings and never serves their
# contents. When control mode is explicitly enabled ([web] control = true or --control), mutations
# require a signed HttpOnly session cookie, double-submit CSRF header, and matching Origin/Host.
# Listens on 127.0.0.1 by default; to expose it, use a tunnel such as `tailscale serve`.

from __future__ import annotations

import hmac
import json
import logging
import shutil
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .config import MASTER, TARGET_LABELS, TARGETS, Config, read_channel_opts
from .jobs import _derive_queue, _verify_queue, job_view, list_jobs, local_files, verify_view, watcher_pid
from .stopping import cli_stopping
from .upload import is_blocked, target_link, target_links, target_problem
from .util import fsize, parse_time, read_jsonl
from .web_control import COOKIE_NAME, MAX_BODY_BYTES, WebControl, check_same_origin
from .youtube import token_info

log = logging.getLogger("twrec")

WEB_HTML = files(__package__).joinpath("index.html").read_text("utf-8")
NET_SKIP = ("lo", "tailscale", "docker", "veth", "br-", "virbr", "wg")
TARGET_FULL_NAMES = {"ia": "Internet Archive", "youtube": "YouTube"}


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
        if len(f) < 9:
            continue
        try:
            rx, tx = rx + int(f[0]), tx + int(f[8])
        except ValueError:
            continue
    return [rx, tx]


def target_views(per: list[dict], now: float, cfg: Config | None = None) -> list[dict]:
    """The state of each upload target of a file, for the page."""
    out = []
    for t in per:
        v = {"target": t["target"], "label": TARGET_LABELS.get(t["target"], t["target"]),
             "status": t.get("status", "pending")}
        if v["status"] == "done":
            v["verified"] = bool(t.get("verified"))
            v["link"] = target_link(t["target"], t)
            if len(links := target_links(t["target"], t)) > 1:  # a file uploaded to YouTube in parts
                v["links"] = links
            if t.get("problem"):
                v["problem"] = t["problem"]
        if t.get("error"):
            v["error"] = str(t["error"])[:400]
        blocked = is_blocked(cfg, t["target"], t) if cfg is not None else bool(t.get("blocked"))
        if v["status"] == "failed" and blocked:
            v.update(attempts=t.get("attempts", 0), blocked=True)  # not retried until the settings change
        elif v["status"] == "failed":
            v.update(attempts=t.get("attempts", 0), next_try_in=max(0, t.get("next_try", 0) - now))
        out.append(v)
    return out


def _upload_target_cards(cfg: Config) -> list[dict]:
    cards = []
    for t in TARGETS:
        enabled = t in cfg.targets
        prob = target_problem(cfg, t) if enabled else None
        card: dict = {
            "target": t,
            "label": TARGET_FULL_NAMES.get(t, TARGET_LABELS[t]),
            "short": TARGET_LABELS[t],
            "enabled": enabled,
            "problem": prob,
        }
        if t == "ia":
            card["configured"] = bool(cfg.ia_access and cfg.ia_secret)
        elif t == "youtube":
            card["has_client"] = bool(cfg.yt_client_id and cfg.yt_client_secret)
            card["token"] = token_info(cfg)
        cards.append(card)
    return cards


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
    state_chans = state.get("channels") or {}
    if opts:
        chan_items = [(l, state_chans.get(l, {}), True) for l in opts]
        for l, c in state_chans.items():
            if l not in opts and (c.get("files") or c.get("recording")):
                chan_items.append((l, c, False))
    else:
        chan_items = [(l, c, False) for l, c in state_chans.items()]
    chans = []
    for login, c, in_list in chan_items:
        files = c.get("files") or ([c["recording"]] if c.get("recording") else [])
        live_since = parse_time(c["live_since"]).timestamp() if c.get("live_since") else None
        switches = cfg.channel_switches(login, opts)
        targets = cfg.channel_targets(login, opts)
        chans.append({
            "login": login, "name": c.get("name") or login, "live": bool(c.get("live")),
            "in_list": in_list,
            "upload": bool(targets), "targets": targets,
            "switches": switches,
            # the channel's own switches that are off (channels.txt): "upload" is the master switch
            "off": [n for n, on in switches.items() if not on],
            "title": c.get("title", ""), "game": c.get("game", ""),
            "recording": bool(files), "segments": len(files),
            "bytes": sum(fsize(f) for f in files),
            "seg_bytes": fsize(c["recording"]) if c.get("recording") else 0,
            "rec_elapsed": now - c["rec_started"] if c.get("rec_started") else None,
            "seg_elapsed": now - c["seg_started"] if c.get("seg_started") else None,
            "live_elapsed": now - live_since if live_since else None,
        })
    jobs = list_jobs(cfg)
    views = {}
    for p, j in jobs:
        status, per = job_view(j, cfg.channel_targets(j.get("login"), opts))
        views[str(p)] = status, target_views(per, now, cfg)
    job_status = {Path(j.get("file", "")).stem: (j, views[str(p)]) for p, j in jobs}
    verify = {Path(k).stem: verify_view(cfg, e) for k, e in _verify_queue(cfg).items()} \
        if cfg.verify_file.exists() else {}
    uploaded: dict[tuple, dict] = {}  # (identifier, file stem) -> {target: record}
    for u in read_jsonl(cfg.base / "uploaded.jsonl"):
        uploaded.setdefault((u.get("identifier"), Path(u.get("file", "")).stem), {})[u.get("target", "ia")] = u
    history = []
    for h in reversed(read_jsonl(cfg.history_file, 200)):
        stem = Path(h.get("file", "")).stem
        jv = job_status.get(stem)
        done = uploaded.get((h.get("identifier"), stem), {})
        if jv:
            j, (status, per) = jv
            h["upload"] = "ready" if status == "queued" else status
            h["error"] = str(j.get("error", ""))[:400] if status == "attention" else \
                "; ".join(f"{t['label']}: {t['error']}" for t in per if t.get("error"))[:400]
        elif done:
            h["upload"] = "uploaded"
            per = target_views([{"target": t, "status": "done", **u} for t, u in done.items()], now, cfg)
            if stem in verify:  # still waiting for a target to verify it
                per = target_views(verify[stem][1], now, cfg)
        else:
            h["upload"], per = "", []
        h["targets"] = per
        history.append(h)
    up = state.get("upload")
    if up and not pid:
        up = None
    if up:
        up = dict(up)
        up.setdefault("phase", "uploading")
        up.setdefault("target", "ia")
        up["label"] = TARGET_LABELS.get(up["target"], up["target"])
    try:
        du = shutil.disk_usage(cfg.output_dir if cfg.output_dir.exists() else cfg.base)
        disk = {"free": du.free, "total": du.total}
    except OSError:
        disk = None
    on = state.get("targets", ["ia"] if state.get("upload_enabled") else [])  # older state.json: IA only
    return {
        "now": now, "running": bool(pid), "pid": pid,
        "last_check_ago": now - state["last_check"] if state.get("last_check") else None,
        "upload_enabled": state.get("upload_enabled"), "upload_master": cfg.upload,
        "config_switches": {MASTER: cfg.upload, **{t: t in cfg.targets for t in TARGETS}},
        "remux_mp4": cfg.remux_mp4,
        "stopping": state.get("stopping") if pid else None,
        "targets": [{"target": t, "label": TARGET_LABELS[t], "enabled": t in cfg.targets,
                     "on": bool(pid) and t in on, "problem": target_problem(cfg, t) if t in cfg.targets else None}
                    for t in TARGETS if t in cfg.targets],
        "upload_targets": _upload_target_cards(cfg),
        "channels": chans, "upload": up, "net": net_bytes(), "disk": disk,
        "queue": [{"login": j.get("login") or p.parent.name,
                   "file": j.get("file"), "status": j.get("status"), "view": views[str(p)][0],
                   "identifier": j.get("identifier"),
                   "error": str(j.get("error", ""))[:400] if j.get("status") == "attention" else "",
                   "held": views[str(p)][0] == "held", "targets": views[str(p)][1],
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
             "status": e["status"], "identifier": e["identifier"], "targets": target_views(e["targets"], now, cfg),
             "unuploaded": bool(e["job"] and e["status"] != "missing"),
             "busy": e["status"] in ("recording", "remuxing", "hashing", "uploading")}
        if e["status"] == "attention":
            f["error"] = str(e["job"].get("error", ""))[:400]
        files.append(f)
    return {"files": files}


def parse_listen(s: str) -> tuple[str, int]:
    host, _, port = str(s).rpartition(":")
    if not port.isdigit():
        sys.exit(f"Invalid listen address: {s!r} (e.g. 8787 or 127.0.0.1:8787)")
    return host or "127.0.0.1", int(port)


HTML_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
API_CSP = "default-src 'none'; frame-ancestors 'none'"


class WebServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, server_address, handler_cls, web_control: WebControl):
        self.web_control = web_control
        super().__init__(server_address, handler_cls)

    def server_close(self):
        try:
            self.web_control.close()
        finally:
            super().server_close()


def make_web_server(cfg: Config, host: str, port: int, control: bool | None = None) -> WebServer:
    enabled = cfg.web_control if control is None else bool(control)
    ctl = WebControl(cfg, enabled=enabled)
    read_api = {"/api/state": web_snapshot, "/api/files": web_files}

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def _client_ip(self) -> str:
            return self.client_address[0] if self.client_address else "?"

        def _is_https(self) -> bool:
            return self.headers.get("X-Forwarded-Proto", "").strip().lower() == "https"

        def _cookie(self, name: str) -> str | None:
            raw = self.headers.get("Cookie")
            if not raw:
                return None
            c = SimpleCookie()
            try:
                c.load(raw)
            except Exception:
                return None
            m = c.get(name)
            return m.value if m else None

        def _session(self) -> dict | None:
            return ctl.verify_session(self._cookie(COOKIE_NAME))

        def _cookie_header(self, value: str, max_age: int | None = None) -> str:
            parts = [f"{COOKIE_NAME}={value}", "HttpOnly", "SameSite=Strict", "Path=/"]
            if max_age is not None:
                parts.append(f"Max-Age={max_age}")
            if self._is_https():
                parts.append("Secure")
            return "; ".join(parts)

        def _send_bytes(self, status: int, body: bytes, ctype: str, csp: str,
                        headers: list[tuple[str, str]] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", csp)
            for k, v in (headers or ()):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, obj: dict, headers: list[tuple[str, str]] | None = None) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8", API_CSP, headers)

        def _read_json_body(self) -> dict | None:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json(415, {"ok": False, "message": "Content-Type must be application/json"})
                return None
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or not raw_len.isdigit():
                self._send_json(400, {"ok": False, "message": "Missing or invalid Content-Length"})
                return None
            length = int(raw_len)
            if length > MAX_BODY_BYTES:
                self._send_json(413, {"ok": False, "message": "Request body too large"})
                return None
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"ok": False, "message": "Invalid JSON body"})
                return None
            if not isinstance(data, dict):
                self._send_json(400, {"ok": False, "message": "JSON body must be an object"})
                return None
            return data

        def _check_origin(self) -> bool:
            if not check_same_origin(
                self.headers.get("Host"),
                self.headers.get("Origin"),
                self.headers.get("Referer"),
            ):
                self._send_json(403, {"ok": False, "message": "Cross-origin request rejected"})
                return False
            return True

        def _require_control_post(self) -> dict | None:
            if not ctl.enabled:
                self._send_json(403, {"ok": False, "message": "Control mode is disabled"})
                return None
            if not self._check_origin():
                return None
            sess = self._session()
            if not sess:
                self._send_json(401, {"ok": False, "message": "Sign in required"})
                return None
            csrf = self.headers.get("X-Twrec-CSRF") or ""
            if not csrf or not hmac.compare_digest(csrf, sess["csrf"]):
                self._send_json(403, {"ok": False, "message": "Invalid CSRF token"})
                return None
            return sess

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/api/session":
                sess = self._session()
                self._send_json(200, {
                    "control": ctl.enabled,
                    "public_view": ctl.public_view,
                    "logged_in": bool(sess),
                    "csrf": sess["csrf"] if sess else None,
                })
                return
            if path in read_api:
                if ctl.enabled and not ctl.public_view and not self._session():
                    self._send_json(401, {"ok": False, "message": "Sign in required"})
                    return
                try:
                    data = read_api[path](cfg)
                except Exception:
                    log.exception("Failed to build %s", path)
                    self.send_error(500, "Internal Server Error")
                    return
                self._send_json(200, data)
                return
            if path == "/api/activity":
                if not ctl.enabled:
                    self._send_json(403, {"ok": False, "message": "Control mode is disabled"})
                    return
                if not self._session():
                    self._send_json(401, {"ok": False, "message": "Sign in required"})
                    return
                self._send_json(200, {"actions": ctl.recent_activity(100)})
                return
            if path == "/api/auth/youtube/status":
                if not ctl.enabled:
                    self._send_json(403, {"ok": False, "message": "Control mode is disabled"})
                    return
                if not self._session():
                    self._send_json(401, {"ok": False, "message": "Sign in required"})
                    return
                q = parse_qs(parsed.query)
                flow_id = q.get("flow_id", [None])[0]
                code, resp = ctl.action_yt_status(flow_id)
                self._send_json(code, resp)
                return
            if path in ("/", "/index.html"):
                if ctl.enabled and parsed.query:
                    q = parse_qs(parsed.query)
                    if "login" in q:
                        code = q["login"][0]
                        if ctl.consume_login_code(code):
                            cookie_val, _, max_age = ctl.create_session(remember=False)
                            log.info("Web [%s] signed in via one-time link", self._client_ip())
                            self._send_bytes(
                                303, b"", "text/plain; charset=utf-8", API_CSP,
                                [("Location", "/"), ("Set-Cookie", self._cookie_header(cookie_val, max_age))],
                            )
                        else:
                            self._send_bytes(
                                303, b"", "text/plain; charset=utf-8", API_CSP,
                                [("Location", "/#login-invalid")],
                            )
                        return
                self._send_bytes(200, WEB_HTML.encode("utf-8"), "text/html; charset=utf-8", HTML_CSP)
                return
            self.send_error(404)

        def do_POST(self):
            path = urlparse(self.path).path
            if not ctl.enabled:
                self._send_json(403, {"ok": False, "message": "Control mode is disabled"})
                return
            ip = self._client_ip()

            if path == "/api/login":
                if not self._check_origin():
                    return
                data = self._read_json_body()
                if data is None:
                    return
                ok, retry_after, msg = ctl.verify_login_token(ip, data.get("token", ""))
                if not ok:
                    if retry_after:
                        self._send_json(429, {"ok": False, "message": msg},
                                        [("Retry-After", str(retry_after))])
                    else:
                        self._send_json(401, {"ok": False, "message": msg})
                    return
                remember = bool(data.get("remember"))
                cookie_val, sess, max_age = ctl.create_session(remember=remember)
                log.info("Web [%s] signed in%s", ip, " (remember 30d)" if remember else "")
                self._send_json(
                    200,
                    {"ok": True, "message": msg, "csrf": sess["csrf"]},
                    [("Set-Cookie", self._cookie_header(cookie_val, max_age))],
                )
                return

            if path == "/api/logout":
                sess = self._require_control_post()
                if not sess:
                    return
                ctl.revoke_session(sess)
                log.info("Web [%s] signed out", ip)
                self._send_json(
                    200, {"ok": True, "message": "Signed out"},
                    [("Set-Cookie", self._cookie_header("", max_age=0))],
                )
                return

            actions = {
                "/api/channels/add": lambda d: ctl.action_add_channels(ip, d),
                "/api/channels/remove": lambda d: ctl.action_remove_channel(ip, d),
                "/api/channels/switch": lambda d: ctl.action_switch_channel(ip, d),
                "/api/files/retry": lambda d: ctl.action_retry_files(ip, d),
                "/api/files/delete": lambda d: ctl.action_delete_files(ip, d),
                "/api/files/resolve": lambda d: ctl.action_resolve_file(ip, d),
                "/api/auth/youtube/start": lambda d: ctl.action_yt_start(ip),
                "/api/auth/youtube/finish": lambda d: ctl.action_yt_finish(ip, d),
                "/api/auth/youtube/cancel": lambda d: ctl.action_yt_cancel(d),
            }
            fn = actions.get(path)
            if fn is None:
                self.send_error(404)
                return
            if not self._require_control_post():
                return
            data = self._read_json_body()
            if data is None:
                return
            try:
                status, resp = fn(data)
            except Exception:
                log.exception("Failed to handle POST %s", path)
                self._send_json(500, {"ok": False, "message": "Internal server error"})
                return
            self._send_json(status, resp)

        def log_message(self, *args):
            pass

    return WebServer((host, port), Handler, ctl)


def announce_web_server(srv: WebServer, host: str, port: int) -> None:
    if srv.web_control.enabled:
        log.info("Status page (control mode): http://%s:%d/", host, port)
        code = srv.web_control.mint_login_code()
        display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        print(f"One-time sign-in link: http://{display_host}:{port}/?login={code}",
              file=sys.stderr, flush=True)
    else:
        log.info("Status page: http://%s:%d/", host, port)


def serve_web(cfg: Config, host: str, port: int, control: bool | None = None) -> None:
    srv = make_web_server(cfg, host, port, control=control)
    announce_web_server(srv, host, port)
    stopped = threading.Event()

    def on_stop():
        stopped.set()
        srv.shutdown()

    with cli_stopping(on_stop=on_stop):
        try:
            srv.serve_forever()
        finally:
            srv.server_close()
    if stopped.is_set():
        log.info("Status page stopped")
