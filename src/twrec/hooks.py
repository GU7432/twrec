"""The item_done hook: a command run once an item is complete, with the path of the item's manifest.

hooks.json: {identifier: {login, date, added, attempts, next_try, error}} - the items waiting for it.
An item is added each time one of its files is finalized, and removed once the hook has succeeded for it.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from . import douyin
from .config import Config
from .jobs import MEDIA_SUFFIXES, _locked_json, job_identifier, list_jobs, needs_remux
from .util import STOP, Stopped, read_jsonl, run, write_json

log = logging.getLogger("twrec")

TRIES = 3
RETRY_AFTER = 600  # seconds after a failure (times the number of failures so far)


def queue_item(cfg: Config, job: dict) -> None:
    """A file of the item was finalized: run the hook for the item once it is complete."""
    if not cfg.item_done_hook:
        return
    ident = job["identifier"]
    entry = {"login": job.get("login"), "date": job.get("date"), "added": time.time()}
    try:
        _locked_json(cfg, cfg.hooks_file, lambda q: q.__setitem__(ident, entry))  # also resets a failed one
    except OSError as e:
        log.warning("Failed to write %s: %s", cfg.hooks_file.name, e)


def is_complete(cfg: Config, ident: str, entry: dict, busy: set[str], now: float) -> bool:
    """Whether nothing more is coming for the item: no recording of it is running or may still join it
    (reconnect_window), and none of its files is unfinished or waiting to be remuxed."""
    if ident in busy:
        return False
    try:
        last = json.loads(cfg.items_file.read_text("utf-8")).get(entry.get("login")) or {}
    except (OSError, ValueError):
        last = {}
    if last.get("identifier") == ident and now - last.get("last", 0) < cfg.reconnect_window:
        return False
    for _, job in list_jobs(cfg):
        if job_identifier(cfg, job) != ident:
            continue
        if job.get("status") in ("recording", "remuxing") or needs_remux(cfg, job):
            return False
    return True


def find_media(cfg: Config, login: str, name: str) -> Path | None:
    """Where a finalized file is now: remuxing changes its suffix."""
    folder, stem = cfg.output_dir / login, Path(name).stem
    for suffix in (".mp4", Path(name).suffix, *MEDIA_SUFFIXES):
        if (p := folder / (stem + suffix)).is_file():
            return p
    return None


def build_manifest(cfg: Config, ident: str, entry: dict) -> dict:
    """The item's files in order (from history.jsonl), each with where it is now and its timing:
    media_start is when its first data arrived (wall clock, seconds since the epoch), start when its
    recording was started, end when it ended. On Twitch, consecutive files overlap by about
    segment_overlap seconds; Douyin files follow each other without overlap."""
    files = [h for h in read_jsonl(cfg.history_file) if h.get("identifier") == ident]
    files.sort(key=lambda h: (h.get("media_start") or h.get("start") or 0, h.get("part") or 0))
    login = entry.get("login") or (files[0].get("login") if files else "")
    for h in files:
        p = find_media(cfg, login, h.get("file", ""))
        h["path"] = str(p) if p else None
    return {
        "identifier": ident, "login": login, "name": files[0].get("name") if files else login,
        "date": entry.get("date"), "platform": "douyin" if douyin.is_douyin(login) else "twitch",
        "overlap": 0 if douyin.is_douyin(login) else cfg.overlap, "created": time.time(), "files": files,
    }


def run_hook(cfg: Config, ident: str, entry: dict) -> bool:
    """Write the manifest and run the hook. Returns whether it succeeded; raises Stopped if twrec is stopping."""
    cfg.manifests_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.manifests_dir / f"{ident}.json"
    write_json(path, build_manifest(cfg, ident, entry))
    cmd = [*cfg.item_done_hook, str(path)]
    log.info("Item %s is complete; running %s", ident, " ".join(cmd))
    try:
        with open(cfg.base / "hooks.log", "ab") as out:
            out.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {ident} ===\n".encode())
            out.flush()
            r = run(cmd, stdout=out, stderr=out, cwd=cfg.base)
    except OSError as e:
        entry["error"] = f"could not start it: {e}"
        return False
    if STOP.is_set():  # it was stopped along with twrec: not a failure, it runs again on the next run
        raise Stopped
    if r.returncode:
        entry["error"] = f"exit status {r.returncode} (see hooks.log)"
        return False
    return True


def run_due(cfg: Config, busy: set[str]) -> bool:
    """Run the hook for every complete item waiting for it. busy: the items being recorded.
    Returns whether it ran."""
    if not cfg.item_done_hook or not cfg.hooks_file.exists():
        return False
    ran = False
    for ident, entry in sorted(_locked_json(cfg, cfg.hooks_file).items()):
        now = time.time()
        if entry.get("attempts", 0) >= TRIES or now < entry.get("next_try", 0):
            continue
        if not is_complete(cfg, ident, entry, busy, now):
            continue
        ran = True
        added = entry.get("added")
        ok = run_hook(cfg, ident, entry)

        def update(q):
            cur = q.get(ident)
            if cur is None or cur.get("added") != added:  # a new file joined it meanwhile: run it again
                return
            if ok:
                del q[ident]
            else:
                tries = cur.get("attempts", 0) + 1
                q[ident] = {**cur, "attempts": tries, "next_try": time.time() + RETRY_AFTER * tries,
                            "error": entry.get("error")}

        _locked_json(cfg, cfg.hooks_file, update)
        if ok:
            log.info("item_done hook for %s done", ident)
        elif entry.get("attempts", 0) + 1 >= TRIES:
            log.error("item_done hook for %s failed %d times (%s); not trying again", ident, TRIES, entry["error"])
        else:
            log.warning("item_done hook for %s failed (%s); will try again", ident, entry["error"])
    return ran
