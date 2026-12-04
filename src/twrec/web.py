"""The status page (HTTP server and its JSON API)."""

# Read-only: only reads state.json / verify.json / derive.json / job sidecars / history.jsonl /
# uploaded.jsonl and file sizes; never touches recordings and never serves their contents. Listens on 127.0.0.1 by default; to expose it, use a tunnel such as
# `tailscale serve` instead of opening a port.

from __future__ import annotations

import json
import logging
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path

from .config import TARGET_LABELS, TARGETS, Config, read_channel_opts
from .jobs import _derive_queue, _verify_queue, job_view, list_jobs, local_files, verify_view, watcher_pid
from .stopping import cli_stopping
from .upload import target_link, target_problem
from .util import fsize, parse_time, read_jsonl

log = logging.getLogger("twrec")

WEB_HTML = files(__package__).joinpath("index.html").read_text("utf-8")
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
        if len(f) < 9:
            continue
        try:
            rx, tx = rx + int(f[0]), tx + int(f[8])
        except ValueError:
            continue
    return [rx, tx]


def target_views(per: list[dict], now: float) -> list[dict]:
    """The state of each upload target of a file, for the page."""
    out = []
    for t in per:
        v = {"target": t["target"], "label": TARGET_LABELS.get(t["target"], t["target"]),
             "status": t.get("status", "pending")}
        if v["status"] == "done":
            v["verified"] = bool(t.get("verified"))
            v["link"] = target_link(t["target"], t)
            if t.get("problem"):
                v["problem"] = t["problem"]
        if t.get("error"):
            v["error"] = str(t["error"])[:400]
        if v["status"] == "failed":
            v.update(attempts=t.get("attempts", 0), next_try_in=max(0, t.get("next_try", 0) - now))
        out.append(v)
    return out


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
        targets = cfg.channel_targets(login, opts)
        chans.append({
            "login": login, "name": c.get("name") or login, "live": bool(c.get("live")),
            "upload": bool(targets), "targets": targets,
            # the channel's own switches that are off (channels.txt): "upload" is the master switch
            "off": [n for n, on in cfg.channel_switches(login, opts).items() if not on],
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
        views[str(p)] = status, target_views(per, now)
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
            per = target_views([{"target": t, "status": "done", **u} for t, u in done.items()], now)
            if stem in verify:  # still waiting for a target to verify it
                per = target_views(verify[stem][1], now)
        else:
            h["upload"], per = "", []
        h["targets"] = per
        history.append(h)
    up = state.get("upload")
    if up and not pid:
        up = None
    if up:
        up = dict(up)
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
        "stopping": state.get("stopping") if pid else None,
        "targets": [{"target": t, "label": TARGET_LABELS[t], "enabled": t in cfg.targets,
                     "on": bool(pid) and t in on, "problem": target_problem(cfg, t) if t in cfg.targets else None}
                    for t in TARGETS if t in cfg.targets],
        "channels": chans, "upload": up, "net": net_bytes(), "disk": disk,
        "queue": [{"file": j.get("file"), "status": j.get("status"), "view": views[str(p)][0],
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
             "status": e["status"], "identifier": e["identifier"], "targets": target_views(e["targets"], now)}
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


def make_web_server(cfg: Config, host: str, port: int) -> ThreadingHTTPServer:
    api = {"/api/state": web_snapshot, "/api/files": web_files}

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in api:
                try:
                    body = json.dumps(api[path](cfg), ensure_ascii=False).encode()
                except Exception:
                    log.exception("Failed to build %s", path)
                    self.send_error(500, "Internal Server Error")
                    return
                ctype, csp = "application/json; charset=utf-8", API_CSP
            elif path in ("/", "/index.html"):
                body, ctype, csp = WEB_HTML.encode(), "text/html; charset=utf-8", HTML_CSP
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", csp)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    return srv


def serve_web(cfg: Config, host: str, port: int) -> None:
    srv = make_web_server(cfg, host, port)
    log.info("Status page: http://%s:%d/", host, port)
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
