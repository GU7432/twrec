"""Internet Archive as an upload target: uploads, MD5 verification and derives."""

from __future__ import annotations

import hashlib
import logging
import re
import time
from pathlib import Path
from urllib.parse import quote

import requests

from . import util
from .config import Config, read_channel_opts
from .jobs import _derive_queue, job_identifier, list_jobs, pending_targets
from .util import check_stop, human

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


HASH_CHUNK = 8 << 20


def file_md5(path: Path, progress=None) -> str:
    check_stop()
    size = path.stat().st_size
    log.info("Hashing %s (%s)...", path.name, human(size))
    h = hashlib.md5()
    done = 0
    if progress:
        progress(0, size)
    with open(path, "rb") as f:
        while True:
            check_stop()
            chunk = f.read(HASH_CHUNK)
            if not chunk:
                break
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, size)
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


def pick_remote_name(job: dict, media: Path, replace: list | None = None) -> tuple[str, bool]:
    """The name to upload media as, and whether IA already has exactly this file under that name.

    Never the name of a different file on IA, e.g. after parts.json was lost: its local copy may be
    long gone. The alternative name is made from the MD5, so that a retry picks the same one again.
    Only a bad copy of this very upload (replace: [name, its MD5], set by maybe_verify) may be overwritten."""
    files = ia_remote_files(job["identifier"])
    if files is None:
        raise RuntimeError("could not check which files are already on IA")
    for name in (media.name, f"{media.stem}_{job['md5'][:8]}{media.suffix}"):
        if name not in files or files[name] == job["md5"] or replace == [name, files[name]]:
            if name != media.name:
                log.warning("IA already has a different %s/%s; uploading as %s",
                            job["identifier"], media.name, name)
            return name, files.get(name) == job["md5"]
    raise RuntimeError(f"IA already has different files named {media.name} and {name}")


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
    opts = read_channel_opts(cfg.channels_file)
    busy = {job_identifier(cfg, j) for _, j in list_jobs(cfg)  # still to be uploaded to this item
            if j.get("status") != "attention" and "ia" in pending_targets(j, cfg.channel_targets(j.get("login"), opts))}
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


# ───────────────────────── As an upload target ─────────────────────────


def problem(cfg: Config) -> str | None:
    """Why nothing can be uploaded to IA right now, or None."""
    if not (cfg.ia_access and cfg.ia_secret):
        return "IA keys not set (config or IA_ACCESS_KEY/IA_SECRET_KEY)"
    return None


def upload(cfg: Config, job: dict, state: dict, media: Path, progress, save) -> dict:
    """Upload a job's media file into its item; returns what to keep about the upload."""
    check_stop()
    name, done = pick_remote_name(job, media, state.get("replace"))
    check_stop()
    if done:  # e.g. twrec was stopped after the upload, but before it was recorded
        log.info("Already on IA, not uploading again: %s/%s", job["identifier"], name)
    else:
        log.info("Uploading %s -> https://archive.org/details/%s (%s, MD5 %s)",
                 media.name, job["identifier"], human(media.stat().st_size), job["md5"])
        ia_upload(cfg, job["identifier"], media, job["metadata"], progress, job["md5"], name)
    log.info("Upload complete: https://archive.org/details/%s/%s", job["identifier"], name)
    queue_derive(cfg, job["identifier"])
    return {"identifier": job["identifier"], "file": name, "md5": job["md5"]}


def verify(cfg: Config, info: dict):
    """"ok", "pending" (IA does not list it yet), None (lookup failed), or ("reupload", why, remote MD5)."""
    remote = ia_remote_md5(info["identifier"], info["file"])
    if remote is None:
        return None
    if remote == "":
        return "pending"
    if remote != info["md5"]:
        return ("reupload", f"MD5 mismatch on IA ({remote}), re-uploading", [info["file"], remote])
    log.info("Verified on IA (MD5 %s): %s/%s", remote, info["identifier"], info["file"])
    return "ok"


def link(info: dict) -> str:
    return f"https://archive.org/details/{info['identifier']}"


def housekeeping(cfg: Config, force: bool = False) -> None:
    maybe_derive(cfg, force=force)


VERIFY_TIMES = (VERIFY_FIRST, VERIFY_RETRY)
