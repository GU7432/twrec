"""Recordings on disk: job sidecars, naming, remuxing, and the state files shared between processes."""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from .config import Config, name_vars, read_channel_opts
from .util import fsync_path, try_lock, unlock, write_json

log = logging.getLogger("twrec")


# ───────────────────────── Shared state ─────────────────────────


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


def watcher_pid(cfg: Config) -> int | None:
    fd = try_lock(cfg.lock_file)
    if fd is not None:
        unlock(fd)
        return None
    try:
        return json.loads(cfg.state_file.read_text()).get("pid")
    except (OSError, ValueError):
        return -1


# ───────────────────────── Jobs ─────────────────────────
# Each recorded segment has a <temp-name>.job.json sidecar that tracks its state:
#   recording -> ready -> (remuxing ->) ready -> uploading -> deleted after a successful upload;
#   remuxing also happens for channels/runs with uploads off, after which the job stays `ready`;
#   on failure it becomes `failed` and a retry is scheduled.
# Each sidecar has a .lock (flock) held by the process currently recording/uploading it;
# if that process dies, the lock is released automatically. The streamlink or ffmpeg working on the
# file inherits the lock, so if it outlives twrec, the job stays locked until it is done too.
# Files are recorded under a temporary name and only get a part number and their final
# name once finished (and known to be valid), so part numbers never have gaps.


def lock_path(job_path: Path) -> Path:
    return job_path.with_name(job_path.name + ".lock")


def list_jobs(cfg: Config) -> list[tuple[Path, dict]]:
    out = []
    for p in sorted(cfg.output_dir.glob("*/*.job.json")):
        try:
            out.append((p, json.loads(p.read_text("utf-8"))))
        except (OSError, ValueError):
            pass
    return out


def is_held(job: dict, upload_on: bool) -> bool:
    """Whether a job is kept locally because uploads are off for its channel. One that is being
    remuxed or uploaded right now is not: turning uploads off does not stop that."""
    return not upload_on and job.get("status") in ("ready", "failed")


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


# ───────────────────────── Naming ─────────────────────────

MEDIA_SUFFIXES = (".ts", ".mp4", ".mkv", ".flv")


def free_path(cfg: Config, want: Path, own: Path) -> Path:
    """`want`, or the same with _2, _3, ... if another recording (any file but `own`) already uses
    that name, or verify.json still has it (even if that file is gone: it is deleted by path later).
    All media suffixes count, since remuxing changes a recording's suffix.
    Hold .parts.lock until the file is in place, so nothing else can pick the same name."""
    try:  # not _verify_queue: it takes .parts.lock, which the caller already holds
        reserved = {Path(k).resolve() for k in json.loads(cfg.verify_file.read_text("utf-8"))}
    except (OSError, ValueError):
        reserved = set()  # must not keep a recording from being finalized; maybe_verify checks the file too
    path, n = want, 2
    while any(p != own and (p.exists() or p.resolve() in reserved)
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
            dst = free_path(cfg, src.with_name(pending["file"]), src)
            job["pending"] = {**pending, "file": dst.name}
            write_json(job_path, job)
            src.rename(dst)
        finally:
            unlock(plock)
    job.update(status="ready", **job.pop("pending"))
    write_json(job_path, job)


# ───────────────────────── Remuxing ─────────────────────────


# ffmpeg's warning about a stream (PID) that it only found after it had chosen what to copy. It drops
# all of that stream. Before ffmpeg 7 or so: "New audio stream 0:2 at pos:..."; now: "... with index 2 at pos:..."
NEW_STREAM_RE = re.compile(r"New \w+ stream .*at pos:.*")


def remux_tmp(src: Path) -> Path:
    return src.with_name(src.stem + ".part.mp4")


def count_packets(path: Path) -> Counter:
    """The number of video and audio packets in a file. Raises OSError if it cannot be read completely:
    ffprobe treats a read error as the end of the file, so read it here and pipe it to ffprobe."""
    with open(path, "rb") as f, subprocess.Popen(
        ["ffprobe", "-v", "quiet", "-count_packets", "-show_entries", "stream=codec_type,nb_read_packets",
         "-of", "json", "-i", "pipe:0"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as p:
        shutil.copyfileobj(f, p.stdin, 1 << 20)
        p.stdin.close()
        out = p.stdout.read()
    if p.returncode != 0:
        raise ValueError(f"ffprobe failed on {path.name}")
    counts = Counter()
    for s in json.loads(out)["streams"]:
        if s.get("codec_type") in ("video", "audio"):
            counts[s["codec_type"]] += int(s.get("nb_read_packets", 0))
    return counts


def check_remux(src: Path, dst: Path) -> None:
    """Raise OSError or ValueError unless dst has every packet of src, and is safely on disk.

    ffmpeg's exit status is not enough: it is 0 even if reading src failed half-way. Its -xerror and
    comparing durations are no use: lost packets and timestamp jumps (filtered ads) are normal in a
    live .ts, and a truncated mp4 still states its full duration.
    This cannot see streams that start mid-file: ffprobe ignores them as well. remux() checks for those."""
    want, got = count_packets(src), count_packets(dst)
    if not want or want != got:
        raise ValueError(f"packets do not match: {dict(want)} in {src.name}, {dict(got)} in the mp4")
    fsync_path(dst)


def remux(src: Path, lock: int | None = None) -> Path | None:
    """Remux src into remux_tmp(src), check it and return it, or None on failure. Leaves src alone.
    lock is the job's lock, which ffmpeg inherits: if it outlives twrec, nothing else may write its output."""
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            log.warning("%s not found, skipping mp4 remux", tool)
            return None
    tmp = remux_tmp(src)
    r = subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-loglevel", "warning", "-i", str(src),  # warning: for NEW_STREAM_RE
         "-map", "0", "-c", "copy", "-movflags", "+faststart", str(tmp)],
        capture_output=True, text=True, pass_fds=() if lock is None else (lock,),
    )
    try:
        if r.returncode != 0:
            raise ValueError(r.stderr.strip()[-300:])
        if m := NEW_STREAM_RE.search(r.stderr):  # other warnings are normal, e.g. after a timestamp jump
            raise ValueError(f"ffmpeg left out a stream that starts mid-file: {m[0]}")
        check_remux(src, tmp)
    except (OSError, ValueError, LookupError) as e:
        log.warning("mp4 remux of %s failed, keeping the original .ts: %s", src.name, e)
        tmp.unlink(missing_ok=True)
        return None
    return tmp


def needs_remux(cfg: Config, job: dict) -> bool:
    f = job.get("file", "")
    # remux_skipped: remux already failed (or ffmpeg was missing) for this file; don't retry in a loop
    return cfg.remux_mp4 and f.endswith(".ts") and job.get("remux_skipped") != f


def remux_job(cfg: Config, path: Path, job: dict, src: Path, lock: int | None = None) -> Path:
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
        if tmp := remux(src, lock):
            plock = try_lock(cfg.base / ".parts.lock", block=True)
            try:
                dst = free_path(cfg, src.with_suffix(".mp4"), src)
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


def prepare_job(cfg: Config, path: Path, job: dict, lock: int | None = None) -> Path | None:
    """With the job's lock held (and passed as lock): finalize a leftover interrupted recording and remux it to mp4 if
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
        media = remux_job(cfg, path, job, media, lock)
    if "remuxed_from" in job:  # the job points at the mp4 now, so the original can go (also after an interruption)
        fsync_path(path.parent)  # first make sure that a power failure cannot undo the mp4's or the job's rename
        (path.parent / job["remuxed_from"]).unlink(missing_ok=True)
        del job["remuxed_from"]
        write_json(path, job)
    return media


def reset_interrupted(path: Path) -> None:
    """Mark a job as ready again if the process remuxing or uploading it died. Only needed with uploads
    off; otherwise process_job picks the job up again anyway."""
    lock = try_lock(lock_path(path))
    if lock is None:
        return  # really is being remuxed or uploaded
    try:
        if not path.exists():
            return  # finished or deleted after it was listed
        job = json.loads(path.read_text("utf-8"))
        if job.get("status") in ("remuxing", "uploading"):
            job["status"] = "ready"
            write_json(path, job)
    finally:
        unlock(lock)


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
        prepare_job(cfg, path, job, lock)
        return True
    finally:
        unlock(lock)


# ───────────────────────── Local files ─────────────────────────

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
            elif is_held(job, opts.get(login, True)):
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
