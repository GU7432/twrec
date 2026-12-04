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

from .config import Config, read_channel_opts
from .jobs import _derive_queue, is_held, list_jobs, local_files, watcher_pid
from .stopping import cli_stopping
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
        rx, tx = rx + int(f[0]), tx + int(f[8])
    return [rx, tx]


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
            h["upload"] = "held" if is_held(j, opts.get(j.get("login"), True)) else j.get("status")
            h["error"] = str(j.get("error", ""))[:400] if j.get("status") in ("failed", "attention") else ""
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
        "stopping": state.get("stopping") if pid else None,
        "upload": up, "net": net_bytes(), "disk": disk,
        "queue": [{"file": j.get("file"), "status": j.get("status"),
                   "identifier": j.get("identifier"), "attempts": j.get("attempts", 0),
                   "error": str(j.get("error", ""))[:400],
                  "held": is_held(j, opts.get(j.get("login"), True)),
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
        job = e["job"]
        if e["status"] in ("failed", "attention"):
            f["error"] = str(job.get("error", ""))[:400]
        if e["status"] == "failed":
            f.update(attempts=job.get("attempts", 0),
                     next_try_in=max(0, job.get("next_try", 0) - now))
        files.append(f)
    return {"files": files}


def parse_listen(s: str) -> tuple[str, int]:
    host, _, port = str(s).rpartition(":")
    if not port.isdigit():
        sys.exit(f"Invalid listen address: {s!r} (e.g. 8787 or 127.0.0.1:8787)")
    return host or "127.0.0.1", int(port)


def make_web_server(cfg: Config, host: str, port: int) -> ThreadingHTTPServer:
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
