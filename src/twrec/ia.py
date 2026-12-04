"""Internet Archive: uploads, MD5 verification and derives."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests

from .config import Config
from .jobs import _derive_queue, _verify_queue, job_identifier, list_jobs, lock_path, prepare_job
from . import util
from .util import Stopped, check_stop, human, try_lock, unlock, write_json

log = logging.getLogger("twrec")

IA_S3 = "https://s3.us.archive.org"
IA_TASKS = "https://archive.org/services/tasks.php"
IA_META = "https://archive.org/metadata"
UPLOAD_TRIES = 6       # attempts per upload before the job fails and is retried later
VERIFY_FIRST = 600     # first MD5 check against IA this long after upload (IA lists files once archived)
VERIFY_RETRY = 1800    # re-check interval while IA does not list the file yet


# ───────────────────────── Upload ─────────────────────────


class _Reader:
    """File wrapper for requests: fixed Content-Length plus progress reporting."""

    def __init__(self, f, size: int, progress):
        self.f, self.size, self.sent, self.progress = f, size, 0, progress

    def __len__(self):
        return self.size

    def read(self, n=-1):
        check_stop()  # twrec is stopping: give up the upload (it is done again on the next run)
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
        # If a file of this name exists after all (pick_remote_name cannot see one that IA does not
        # list yet), IA keeps it under history/ instead of losing it (the default of `ia upload` too)
        "x-archive-keep-old-version": "1",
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
        while True:
            check_stop()
            chunk = f.read(8 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def ia_upload(cfg: Config, identifier: str, media: Path, meta: dict, progress, md5: str, name: str) -> None:
    """Upload media as `name`, replacing any file of that name (see pick_remote_name)."""
    size = media.stat().st_size
    url = f"{IA_S3}/{identifier}/{quote(name)}"
    headers = ia_headers(cfg, meta, size)
    headers["Content-MD5"] = md5  # IA S3 rejects the upload if what it received does not match (as `ia upload --verify`)
    last = ""
    for attempt in range(1, UPLOAD_TRIES + 1):
        check_stop()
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
        check_stop()  # if twrec began stopping during a failed request, give up rather than failing the job
        if attempt == UPLOAD_TRIES:
            break
        wait = 30 * attempt
        log.warning("Upload of %s failed (%s), retrying in %ds", media.name, last, wait)
        util.pause(wait)
    raise RuntimeError(last)


# ───────────────────────── Verify and derive ─────────────────────────


def ia_remote_files(identifier: str) -> dict[str, str] | None:
    """{name: MD5} of the files IA lists in an item ("" if it has no MD5); empty if there is no such
    item yet; None if the lookup failed."""
    try:
        r = requests.get(f"{IA_META}/{identifier}/files", timeout=30)
        r.raise_for_status()
        body = r.json()
        if "result" not in body:
            # A missing item is a 200 with this error; anything else says nothing about the item
            if str(body.get("error", "")).startswith("Couldn't locate item"):
                return {}
            raise ValueError(f"unexpected response: {str(body)[:200]}")
        return {f["name"]: str(f.get("md5") or "").lower() for f in body["result"]}
    except (requests.RequestException, ValueError, LookupError, AttributeError, TypeError) as e:
        log.warning("Failed to fetch file list of %s: %s; will retry", identifier, e)
        return None


def ia_remote_md5(identifier: str, name: str) -> str | None:
    """The MD5 IA lists for a file; "" if IA does not list it yet; None if the lookup failed."""
    files = ia_remote_files(identifier)
    return None if files is None else files.get(name, "")


def pick_remote_name(job: dict, media: Path) -> tuple[str, bool]:
    """The name to upload media as, and whether IA already has exactly this file under that name.

    Never the name of a different file on IA, e.g. after parts.json was lost: its local copy may be
    long gone. The alternative name is made from the MD5, so that a retry picks the same one again.
    Only a bad copy of this very upload ("replace", set by maybe_verify) may be overwritten."""
    files = ia_remote_files(job["identifier"])
    if files is None:
        raise RuntimeError("could not check which files are already on IA")
    for name in (media.name, f"{media.stem}_{job['md5'][:8]}{media.suffix}"):
        if name not in files or files[name] == job["md5"] or job.get("replace") == [name, files[name]]:
            if name != media.name:
                log.warning("IA already has a different %s/%s; uploading as %s",
                            job["identifier"], media.name, name)
            return name, files.get(name) == job["md5"]
    raise RuntimeError(f"IA already has different files named {media.name} and {name}")


def is_uploaded_copy(media: Path, e: dict) -> bool:
    """Whether media still is the file that verify entry e was made for. If that one was removed by
    hand, another recording may be using its path now. The MD5 is only computed if size or mtime differ."""
    try:
        st = media.stat()
        return (e["job"].get("md5_of") == [media.name, st.st_size, st.st_mtime_ns]
                or file_md5(media) == e["md5"])
    except FileNotFoundError:
        return False


def maybe_verify(cfg: Config, check_now: bool = False) -> None:
    """Compare each uploaded file's MD5 with what IA lists. Re-queue the upload on a mismatch;
    once verified, delete the local file after keep_hours (if delete_after_upload)."""
    now = time.time()
    for key, e in _verify_queue(cfg).items():
        check_stop()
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
                if not is_uploaded_copy(media, e):
                    log.warning("Not re-uploading %s: the uploaded file was removed or replaced", media.name)
                elif not job_path.exists():
                    write_json(job_path, {**e["job"], "status": "ready", "attempts": 0,
                                          "replace": [e["file"], remote],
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
            if is_uploaded_copy(media, e):
                media.unlink(missing_ok=True)
                log.info("Deleted local copy (verified, kept %g h): %s", cfg.ia_keep_hours, media.name)
            elif media.exists():
                log.warning("Not deleting %s: it is not the file that was uploaded", media.name)
            _verify_queue(cfg, lambda q: q.pop(key, None))


def queue_derive(cfg: Config, identifier: str) -> None:
    if cfg.ia_derive:
        _derive_queue(cfg, lambda q: q.__setitem__(identifier, time.time()))


def maybe_derive(cfg: Config, force: bool = False) -> None:
    """Queue a derive for each item that has no files still recording/pending upload and whose last
    upload was more than derive_delay ago. Files that need attention do not hold it up (that may take
    days); uploading them later queues another derive."""
    q = _derive_queue(cfg)
    if not q:
        return
    busy = {job_identifier(cfg, j) for _, j in list_jobs(cfg) if j.get("status") != "attention"}
    for ident, last in q.items():
        check_stop()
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


# ───────────────────────── Upload queue ─────────────────────────


def process_job(cfg: Config, path: Path, progress, retry: bool = False, on_start=None) -> bool:
    """Process a single job; with retry, a failed one is retried even if its next try is not due yet.
    on_start(job, size) is called right before uploading, when the job has its final file name and item.
    Returns True if anything was attempted (success or failure)."""
    lock = try_lock(lock_path(path))
    if lock is None:
        return False  # still recording, or another process is uploading it
    try:
        if not path.exists():
            return False  # deleted (`twrec delete`) after it was listed
        job = json.loads(path.read_text("utf-8"))
        if job.get("status") == "attention":
            return False  # only `twrec resolve` changes that, not even retry
        if not retry and job.get("status") == "failed" and time.time() < job.get("next_try", 0):
            return False
        media = prepare_job(cfg, path, job, lock)
        if media is None:
            return True
        st = media.stat()
        check_stop()
        if job.get("md5_of") != [media.name, st.st_size, st.st_mtime_ns]:
            job["md5"] = file_md5(media)
            job["md5_of"] = [media.name, st.st_size, st.st_mtime_ns]
        check_stop()
        before = job["status"]
        job["status"] = "uploading"
        write_json(path, job)
        if on_start:
            on_start(job, st.st_size)
        try:
            name, done = pick_remote_name(job, media)
            check_stop()
            if done:  # e.g. twrec was stopped after the upload, but before it was recorded
                log.info("Already on IA, not uploading again: %s/%s", job["identifier"], name)
            else:
                log.info("Uploading %s -> https://archive.org/details/%s (%s, MD5 %s)",
                         media.name, job["identifier"], human(st.st_size), job["md5"])
                ia_upload(cfg, job["identifier"], media, job["metadata"], progress, job["md5"], name)
        except Stopped:  # twrec is stopping: not a failure, and it is uploaded again on the next run
            job["status"] = before
            write_json(path, job)
            log.info("Upload of %s stopped; it starts again on the next run", media.name)
            raise
        except Exception as e:
            job["attempts"] = job.get("attempts", 0) + 1
            delay = min(6 * 3600, 300 * 2 ** (job["attempts"] - 1))
            job.update(status="failed", error=str(e), next_try=time.time() + delay)
            write_json(path, job)
            log.error("Upload of %s failed: %s (retrying in %d min)", media.name, e, delay // 60)
            return True
        log.info("Upload complete: https://archive.org/details/%s/%s", job["identifier"], name)
        queue_derive(cfg, job["identifier"])
        record = {"time": datetime.now(timezone.utc).isoformat(), "identifier": job["identifier"],
                  "file": media.name, "size": st.st_size, "md5": job["md5"]}
        if name != media.name:  # "file" stays the local name: the status page matches it with the history
            record["uploaded_as"] = name
        with open(cfg.base / "uploaded.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        entry = {"identifier": job["identifier"], "file": name, "md5": job["md5"],
                 "uploaded": time.time(), "next_check": time.time() + VERIFY_FIRST,
                 "job_path": str(path), "job": {k: v for k, v in job.items() if k not in ("error", "replace")}}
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
