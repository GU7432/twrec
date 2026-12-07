"""Recordings on disk: job sidecars, naming, remuxing, and the state files shared between processes."""

from __future__ import annotations

import json
import logging
import re
import shutil
import signal
import subprocess
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from .config import TARGET_LABELS, TARGETS, Config, name_vars, read_channel_opts
from .util import STOP, Child, check_stop, fsync_path, run, try_lock, unlock, write_json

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


def normalize_verify(entry: dict) -> dict:
    """Entries by older versions are for IA only: {identifier, file, md5, uploaded, next_check,
    verified, job_path, job}. Now each target has its own part:
    {md5, job_path, job, targets: {target: {uploaded, next_check, verified, ...}}}."""
    if "targets" not in entry:
        keep = ("md5", "job_path", "job")
        entry = {**{k: entry[k] for k in keep if k in entry},
                 "targets": {"ia": {k: v for k, v in entry.items() if k not in ("job_path", "job")}}}
    return entry


def _verify_queue(cfg: Config, update=None) -> dict:
    """Uploaded files awaiting verification and/or local deletion: {local path: entry}, see normalize_verify.
    A file stays here until each target it was uploaded to has verified it and it is deleted (or kept,
    with delete_after_upload off)."""
    def normalized(q):
        for k in list(q):
            q[k] = normalize_verify(q[k])
        if update:
            update(q)

    q = _locked_json(cfg, cfg.verify_file, normalized if update else None)
    return q if update else {k: normalize_verify(v) for k, v in q.items()}


def describe_targets(per: list[dict]) -> str:
    """'IA ✓ · YouTube failed' for the per-target states of job_view / verify_view."""
    words = []
    for t in per:
        st = t.get("status")
        if st == "done":
            st = "✗ " + t["problem"] if t.get("problem") else "✓" if t.get("verified") else "uploaded"
        elif st == "pending":
            st = "queued"
        words.append(f"{TARGET_LABELS.get(t['target'], t['target'])} {st}")
    return " · ".join(words)


def verify_view(cfg: Config, e: dict) -> tuple[str, list[dict]]:
    """How an uploaded file looks to the user: its overall status and the state of each target."""
    per = [{"target": t, "status": "done", **v} for t, v in e["targets"].items()]
    if any(v.get("problem") for v in per):
        return "uploaded, problem", per
    if per and all(v.get("verified") for v in per) and cfg.delete_after_upload:
        last = max(v["uploaded"] for v in per)
        hrs = max(0, (last + cfg.keep_hours * 3600 - time.time()) / 3600)
        return f"uploaded, auto-delete in {hrs:.1f} h", per
    return "uploaded, verifying", per


def watcher_pid(cfg: Config) -> int | None:
    """The PID of the running `twrec run` (None if there is none; -1 if it is running but its PID is unknown).
    It holds a lock on .twrec.lock, and writes its PID there."""
    fd = try_lock(cfg.lock_file)
    if fd is not None:
        unlock(fd)
        return None
    try:
        return int(cfg.lock_file.read_text().split()[0])
    except (OSError, ValueError, IndexError):  # an older version writes it only to state.json
        pass
    try:
        return json.loads(cfg.state_file.read_text()).get("pid") or -1
    except (OSError, ValueError):
        return -1


# ───────────────────────── Jobs ─────────────────────────
# Each recorded segment has a <temp-name>.job.json sidecar that tracks its state:
#   recording -> ready -> (remuxing ->) ready -> uploading -> deleted after a successful upload;
#   remuxing also happens for channels/runs with uploads off, after which the job stays `ready`;
#   if the upload fails it becomes `failed` and a retry is scheduled;
#   if the remux fails it becomes `attention`: nothing touches it until the user runs `twrec resolve`.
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


def is_held(job: dict, active) -> bool:
    """Whether a job is kept locally because uploads are off for its channel (active: the channel's
    upload targets, or a bool for whether it has any). One that is being remuxed or uploaded right now
    is not: turning uploads off does not stop that."""
    return not active and job.get("status") in ("ready", "failed")


# Each job has the state of each upload target in job["targets"][target]:
#   {"status": "pending" | "uploading" | "failed" | "done", "attempts", "error", "next_try", ...}
# plus whatever the target keeps (IA: "replace"; YouTube: the resumable upload session, "video_id").
# A target without an entry is pending. Older versions only had IA, and kept its state at the top
# level: status "failed", attempts, error, next_try, replace.
OLD_IA_KEYS = ("attempts", "error", "next_try", "replace")


def job_targets(job: dict) -> dict:
    """job["targets"], creating it from what older versions wrote. Changes job in place."""
    if "targets" not in job:
        ia = {k: job.pop(k) for k in OLD_IA_KEYS if k in job}
        if job.get("status") == "failed":
            job["status"] = "ready"
            ia["status"] = "failed"
        elif job.get("status") != "attention":
            ia.pop("error", None)  # e.g. "MD5 mismatch on IA, re-uploading": shown as pending now
        if ia.get("attempts") == 0 and len(ia) == 1:
            ia = {}
        job["targets"] = {"ia": ia} if ia else {}
        if job.get("status") == "attention" and "error" in ia:  # the remux failure stays the job's own
            job["error"] = ia.pop("error")
    return job["targets"]


def target_state(job: dict, target: str) -> dict:
    return job_targets(job).get(target) or {"status": "pending"}


def pending_targets(job: dict, active) -> list[str]:
    """The targets in active that this job still has to be uploaded to."""
    return [t for t in active if target_state(job, t).get("status") != "done"]


def reset_uploading(job: dict) -> bool:
    """After the process hashing or uploading a job died: mark it, and the target it was uploading to, as not
    uploading any more (the target keeps what it needs to resume). Returns whether anything changed."""
    if job.get("status") not in ("uploading", "hashing"):
        return False
    job["status"] = "ready"
    for state in job_targets(job).values():
        if state.get("status") == "uploading":
            state["status"] = "pending"
    return True


def job_view(job: dict, active) -> tuple[str, list[dict]]:
    """How a job looks to the user: its overall status, and the state of each upload target that
    is active for its channel or that it was already uploaded to. Overall status is one of recording,
    remuxing, hashing, uploading, attention, held (uploads off), failed (every pending target failed), queued."""
    job = json.loads(json.dumps(job))  # job_targets changes it
    status = job.get("status", "?")
    targets = job_targets(job)
    shown = [t for t in TARGETS if t in active or targets.get(t, {}).get("status") == "done"]
    per = [{"target": t, **target_state(job, t)} for t in shown]
    if status in ("ready", "failed"):
        pending = [p for p in per if p["target"] in active and p.get("status") != "done"]
        if not active:
            status = "held"
        elif pending and all(p.get("status") == "failed" for p in pending):
            status = "failed"
        else:
            status = "queued"
    return status, per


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
    parted = not (part == 1 and not cfg.segment)
    stem = f"{base}-p{part}" if parted else base
    return {"file": stem + suffix, "identifier": ident, "part": part, "parted": parted, "metadata": meta}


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


class Interrupted(Exception):
    """ffmpeg or ffprobe was told to stop, which says nothing about the recording."""


MAX_INTERRUPTED = 3  # then it is treated as a failure, so that it cannot go on forever (not counting twrec's own stops)


def check_exit(tool: str, returncode: int, stderr: str = "") -> None:
    """Raise Interrupted or ValueError unless the tool succeeded. Ctrl+C and systemd send their signal
    to every process of twrec; on SIGINT and SIGTERM, ffmpeg exits with 255. When twrec itself is
    stopping now, it may SIGKILL ffmpeg/ffprobe."""
    if returncode in (255, -signal.SIGINT, -signal.SIGTERM, -signal.SIGHUP) or (
        returncode == -signal.SIGKILL and STOP.is_set()
    ):
        raise Interrupted(f"{tool} was stopped")
    if returncode != 0:
        raise ValueError(f"{tool} failed ({returncode}): {stderr.strip()[-300:]}")


def need_tools(*tools: str) -> None:
    for tool in tools:
        if not shutil.which(tool):
            raise FileNotFoundError(f"{tool} not found")


PROBE = ["ffprobe", "-v", "quiet", "-count_packets", "-show_entries",
         "format=format_name:stream=codec_type,nb_read_packets", "-of", "json", "-i"]


def parse_packets(probed: dict) -> Counter:
    counts = Counter()
    for s in probed["streams"]:
        if s.get("codec_type") in ("video", "audio"):
            counts[s["codec_type"]] += int(s.get("nb_read_packets", 0))
    return counts


def count_packets(path: Path) -> Counter:
    """The number of video and audio packets in a file. Raises OSError if it cannot be read completely:
    ffprobe treats a read error as the end of the file, so read it here and pipe it to ffprobe."""
    out = None
    try:
        with open(path, "rb") as f, Child(
            [*PROBE, "pipe:0"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as p:
            shutil.copyfileobj(f, p.stdin, 1 << 20)
            p.stdin.close()
            out = p.stdout.read()
    except BrokenPipeError:
        pass  # ffprobe is gone: its exit status says why
    check_exit("ffprobe", p.returncode)
    if out is None:
        raise ValueError(f"ffprobe did not read all of {path.name}")
    return parse_packets(json.loads(out))


def check_replacement(mp4: Path) -> None:
    """Raise OSError or ValueError unless the user's own mp4 can be opened and has video and audio. Whether
    it is complete is up to them. Not count_packets: most mp4s cannot be read from a pipe (no faststart)."""
    need_tools("ffprobe")
    r = run([*PROBE, str(mp4.resolve())], capture_output=True, text=True)
    check_exit("ffprobe", r.returncode)
    probed = json.loads(r.stdout)
    if "mp4" not in probed["format"]["format_name"].split(","):
        raise ValueError(f"{mp4.name} is not an mp4")
    counts = parse_packets(probed)
    if not (counts["video"] and counts["audio"]):
        raise ValueError(f"{mp4.name} does not have both video and audio")


def read_adts(f) -> Counter:
    """Count the frames of an ADTS stream by their format: (profile, sample rate index, channel configuration).
    Raises ValueError if anything in it is not a complete frame."""
    formats = Counter()
    buf = b""
    while chunk := f.read(1 << 20):
        buf += chunk
        i = 0
        while len(buf) - i >= 7:  # the size of the header
            b1, b2, b3, b4, b5 = buf[i + 1:i + 6]
            size = (b3 & 3) << 11 | b4 << 3 | b5 >> 5
            if buf[i] != 0xFF or b1 & 0xF6 != 0xF0 or size < 7:
                raise ValueError("cannot check the audio format: invalid ADTS header")
            if i + size > len(buf):
                break
            formats[b2 >> 6, b2 >> 2 & 15, (b2 & 1) << 2 | b3 >> 6] += 1
            i += size
        buf = buf[i:]
    if buf:
        raise ValueError("cannot check the audio format: incomplete ADTS frame")
    return formats


def check_audio_format(src: Path, packets: int) -> None:
    """Raise OSError or ValueError unless each audio stream of src has the same format from start to end.

    In a .ts every AAC frame states its format, but an mp4 only has one for the whole stream, from its
    start. So after e.g. a change from 48 to 44.1 kHz, the mp4 plays at the wrong pitch, with gaps.
    ffmpeg does not mind, and the packets are all there. Only AAC can be checked; anything else fails.
    packets is the number of audio packets in src: a read error would look like the end of the file."""
    r = run(["ffprobe", "-v", "quiet", "-select_streams", "a", "-show_entries", "stream=index",
                        "-of", "json", "-i", str(src)], capture_output=True, text=True)
    check_exit("ffprobe", r.returncode)
    frames = 0
    for stream in json.loads(r.stdout)["streams"]:
        with Child(  # this only extracts the audio frames, without decoding them
            ["ffmpeg", "-nostdin", "-loglevel", "quiet", "-i", str(src), "-map", f"0:{stream['index']}",
             "-c", "copy", "-f", "adts", "pipe:1"], stdout=subprocess.PIPE,
        ) as p:
            try:
                formats, error = read_adts(p.stdout), None
            except ValueError as e:
                formats, error = Counter(), e
                while p.stdout.read(1 << 20):
                    pass  # let ffmpeg finish, so that its exit status is its own
        check_exit("ffmpeg (checking the audio format)", p.returncode)
        if error:
            raise error
        if len(formats) > 1:
            raise ValueError("the audio format changes mid-file, which an mp4 cannot store: "
                             + ", ".join(f"{describe_adts(*k)} ({n} frames)" for k, n in formats.items()))
        frames += formats.total()
    if frames != packets:
        raise ValueError(f"cannot check the audio format: read {frames} of {packets} frames")


ADTS_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)


def describe_adts(profile: int, rate: int, channels: int) -> str:
    hz = f"{ADTS_RATES[rate]} Hz" if rate < len(ADTS_RATES) else f"unknown sample rate {rate}"
    return f"AAC profile {profile + 1}, {hz}, channel configuration {channels}"


def check_remux(src: Path, dst: Path) -> None:
    """Raise OSError or ValueError unless dst has every packet of src, its audio can be stored in an
    mp4, and dst is safely on disk.

    ffmpeg's exit status is not enough: it is 0 even if reading src failed half-way. Its -xerror and
    comparing durations are no use: lost packets and timestamp jumps (filtered ads) are normal in a
    live .ts, and a truncated mp4 still states its full duration.
    This cannot see streams that start mid-file: ffprobe ignores them as well. remux() checks for those."""
    want, got = count_packets(src), count_packets(dst)
    if not want or want != got:
        raise ValueError(f"packets do not match: {dict(want)} in {src.name}, {dict(got)} in the mp4")
    check_audio_format(src, want["audio"])
    fsync_path(dst)


def remux(src: Path, lock: int | None = None) -> Path:
    """Remux src into remux_tmp(src), check it and return it. Leaves src alone. Raises Interrupted, or
    OSError, ValueError or LookupError if it failed.
    lock is the job's lock, which ffmpeg inherits: if it outlives twrec, nothing else may write its output."""
    need_tools("ffmpeg", "ffprobe")
    tmp = remux_tmp(src)
    try:
        r = run(
            ["ffmpeg", "-nostdin", "-y", "-loglevel", "warning", "-i", str(src),  # warning: for NEW_STREAM_RE
             # -dn: an mp4 cannot store Twitch's timed_id3 data. ffmpeg writes it anyway, but leaves it out of
             # the mdat box's size, so the end of the video and audio is outside of that box
             "-map", "0", "-dn", "-c", "copy", "-movflags", "+faststart", str(tmp)],
            capture_output=True, text=True, errors="replace", pass_fds=() if lock is None else (lock,),
        )
        check_exit("ffmpeg", r.returncode, r.stderr)
        if m := NEW_STREAM_RE.search(r.stderr):  # other warnings are normal, e.g. after a timestamp jump
            raise ValueError(f"ffmpeg left out a stream that starts mid-file: {m[0]}")
        check_remux(src, tmp)
    except (Exception, KeyboardInterrupt):
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def needs_remux(cfg: Config, job: dict) -> bool:
    # upload_ts: the user chose to upload the .ts itself (`twrec resolve --upload-ts`)
    return (cfg.remux_mp4 and job.get("file", "").endswith((".ts", ".flv")) and not job.get("upload_ts")
            and job.get("status") != "attention")


def set_attention(path: Path, job: dict, reason: str) -> None:
    """Keep the .ts, but do not upload, delete or remux it until the user has dealt with it."""
    job.update(status="attention", error=" ".join(reason.split()))
    for key in ("remux_to", "remux_skipped", "interrupted"):
        job.pop(key, None)
    write_json(path, job)
    log.error("%s needs attention: the mp4 remux failed, so the recording is kept as it is and not uploaded "
              "(see `twrec resolve`): %s", job["file"], job["error"])


def remux_job(cfg: Config, path: Path, job: dict, src: Path, lock: int | None = None) -> Path | None:
    """Remux src, point the job at the mp4 and return that; the original is left for prepare_job to
    delete. Returns None if the job needs attention now, or if it was interrupted and is tried again.

    "remux_to" is saved just before the finished temporary file is renamed to it. So if it is set and
    the temporary file is gone, that rename was done and the mp4 is ours; any other existing mp4
    belongs to another recording and must not be overwritten."""
    if job.get("remux_skipped") == src.name:  # from an older version, which then uploaded the .ts
        set_attention(path, job, "an earlier mp4 remux failed (see twrec.log)")
        return None
    status = job.get("status")
    if status == "remuxing":  # an earlier remux was interrupted
        status = "ready"
    dst = path.parent / job["remux_to"] if "remux_to" in job else None
    if dst is None or not dst.exists() or remux_tmp(src).exists():
        dst = None
        job.pop("remux_to", None)
        job["status"] = "remuxing"
        write_json(path, job)
        try:
            tmp = remux(src, lock)
        except Interrupted as e:
            if STOP.is_set():  # twrec itself is stopping: that is no reason to give up on this remux
                job["status"] = status
                write_json(path, job)
                log.info("mp4 remux of %s stopped; it is done on the next run", src.name)
                return None
            job["interrupted"] = job.get("interrupted", 0) + 1
            if job["interrupted"] >= MAX_INTERRUPTED:
                set_attention(path, job, f"{e} {MAX_INTERRUPTED} times")
            else:
                job["status"] = status
                write_json(path, job)
                log.warning("mp4 remux of %s was interrupted (%s); will try again", src.name, e)
            return None
        except (OSError, ValueError, LookupError) as e:
            set_attention(path, job, str(e) or repr(e))
            return None
        plock = try_lock(cfg.base / ".parts.lock", block=True)
        try:
            dst = free_path(cfg, src.with_suffix(".mp4"), src)
            job["remux_to"] = dst.name
            write_json(path, job)
            tmp.replace(dst)
        finally:
            unlock(plock)
    for key in ("remux_to", "interrupted"):
        job.pop(key, None)
    job.update(file=dst.name, remuxed_from=src.name, status=status)
    write_json(path, job)
    return dst


def prepare_job(cfg: Config, path: Path, job: dict, lock: int | None = None) -> Path | None:
    """With the job's lock held (and passed as lock): finalize a leftover interrupted recording and remux it to mp4 if
    enabled. Returns the media file, or None if it must not be uploaded (now): the job was removed, or
    the remux failed or was interrupted. Not for jobs that need attention."""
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
        if media is None:
            return None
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
        if job.get("status") == "remuxing" or reset_uploading(job):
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


def resolve_job(cfg: Config, path: Path, mp4: Path | None = None, upload_ts: bool = False) -> Path:
    """Put a job that needs attention back in the queue: with the user's own mp4, with the .ts as it is,
    or else by remuxing it again right now. Returns its media file; raises OSError, ValueError, LookupError
    or Interrupted, and then the job still needs attention (unless the new remux was interrupted)."""
    lock = try_lock(lock_path(path))
    if lock is None:
        raise ValueError("busy: another process is handling it right now")
    try:
        job = json.loads(path.read_text("utf-8"))
        if job.get("status") != "attention":
            raise ValueError("it does not need attention (any more)")
        src = path.parent / job["file"]
        if mp4:
            job["file"] = add_replacement(cfg, src, mp4).name
        elif not src.exists():
            raise ValueError(f"{src.name} is missing")
        elif upload_ts:
            job["upload_ts"] = True
        elif not cfg.remux_mp4:
            raise ValueError("remux_mp4 is off in the config, so it would not be remuxed")
        job["status"] = "ready"
        for key in ("error", "next_try", "attempts"):  # the latter two: from older versions
            job.pop(key, None)
        if mp4 or upload_ts:
            write_json(path, job)
            return path.parent / job["file"]
        media = prepare_job(cfg, path, job, lock)  # saves the job itself, also if it fails
        if media is None:
            if job["status"] == "attention":
                raise ValueError(job["error"])
            raise Interrupted("interrupted; it will be tried again")
        return media
    finally:
        unlock(lock)


def add_replacement(cfg: Config, src: Path, mp4: Path) -> Path:
    """Copy the user's mp4 next to src, under src's name, and return it. Never replaces another file.
    If it already is exactly there, use it as it is. Keeps src."""
    check_replacement(mp4)
    mp4 = mp4.resolve()
    entry = next((e for e in local_files(cfg) if e["path"] == mp4), None)
    if entry and entry["status"] != "local only":
        raise ValueError(f"{mp4.name} belongs to another recording ({entry['status']})")
    dst = src.with_suffix(".mp4")
    if mp4 == dst.resolve():
        fsync_path(dst)
        return dst
    tmp = remux_tmp(src)
    if mp4 == tmp.resolve():
        raise ValueError(f"{mp4.name} is a name that twrec uses itself; rename it first")
    try:
        check_stop()
        shutil.copyfile(mp4, tmp)
        check_stop()
        fsync_path(tmp)
        plock = try_lock(cfg.base / ".parts.lock", block=True)
        try:
            dst = free_path(cfg, dst, src)
            tmp.rename(dst)
        finally:
            unlock(plock)
    except (Exception, KeyboardInterrupt):
        tmp.unlink(missing_ok=True)
        raise
    fsync_path(dst.parent)  # before the job points at it
    return dst


# ───────────────────────── Local files ─────────────────────────

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def local_files(cfg: Config) -> list[dict]:
    """Every recording on disk (plus jobs whose file is missing), with its state, sorted by
    channel, date and name. Each entry: login, path, job_path, job, date, identifier, size, status,
    targets (the state of each upload target, see job_view and verify_view)."""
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
        targets = []
        if job:
            status, targets = job_view(job, cfg.channel_targets(login, opts))
            if not st:
                status = "missing"
            for t in targets:  # uploaded to some targets already: their verification is in verify.json
                if v and t["target"] in v["targets"]:
                    t.update(v["targets"][t["target"]])
        elif v:
            status, targets = verify_view(cfg, v)
        else:
            status = "local only"  # not tracked: uploaded and verified with delete_after_upload off, or copied in
        m = DATE_RE.search(f.name)
        date = info.get("date") or (m.group(0) if m else
                                    datetime.fromtimestamp(st.st_mtime, cfg.tz).strftime("%Y-%m-%d") if st else "?")
        out.append({"login": login, "path": f, "job_path": job_path, "job": job, "date": date,
                    "identifier": info.get("identifier") or "",
                    "size": st.st_size if st else 0, "status": status, "targets": targets})
    out.sort(key=lambda e: (e["login"], e["date"], e["path"].name))
    return out


def delete_entry(e: dict) -> str | None:
    """Delete one recording and its job. Returns an error message if it is busy."""
    lock = None
    if e["job_path"]:
        lock = try_lock(lock_path(e["job_path"]))
        if lock is None:
            return "busy (recording, remuxing, hashing or uploading right now)"
    try:
        e["path"].unlink(missing_ok=True)
        if e["job_path"]:
            e["job_path"].unlink(missing_ok=True)
            lock_path(e["job_path"]).unlink(missing_ok=True)
        return None
    finally:
        unlock(lock)


def delete_entries(cfg: Config, entries: list[dict]) -> tuple[list[dict], list[tuple[dict, str]]]:
    """Delete local recordings and clean up their verify.json entries.
    Returns (deleted, [(entry, reason), ...])."""
    deleted, skipped = [], []
    for e in entries:
        err = delete_entry(e)
        if err:
            skipped.append((e, err))
        else:
            deleted.append(e)
    gone = {str(e["path"]) for e in entries if not e["path"].exists()}
    if gone and cfg.base.exists():  # drop verify entries of deleted uploaded files
        _verify_queue(cfg, lambda q: [q.pop(k) for k in list(q) if str(Path(k).resolve()) in gone])
    return deleted, skipped


def retry_job(cfg: Config, path: Path) -> list[str]:
    """Schedule all failed targets of a job for immediate retry by setting next_try to 0.
    Returns the target names that were updated. Raises ValueError if the job is busy, missing or needs attention."""
    lock = try_lock(lock_path(path))
    if lock is None:
        raise ValueError("busy: another process is handling it right now")
    try:
        if not path.exists():
            raise ValueError("job is no longer in the queue")
        job = json.loads(path.read_text("utf-8"))
        if job.get("status") == "attention":
            raise ValueError("file needs attention; resolve it first")
        targets = job_targets(job)
        retried = []
        for t, state in targets.items():
            if state.get("status") == "failed":
                state["next_try"] = 0
                state.pop("blocked", None)
                retried.append(t)
        if retried:
            write_json(path, job)
        return retried
    finally:
        unlock(lock)


def candidate_mp4s(cfg: Config, entry: dict) -> list[dict]:
    """Existing local-only .mp4 files in the same channel folder that can be picked for `resolve --use`."""
    skip = remux_tmp(entry["path"]).resolve()
    out = []
    for e in local_files(cfg):
        if (e["login"] == entry["login"] and e["status"] == "local only"
                and e["path"].suffix.lower() == ".mp4" and e["path"].resolve() != skip):
            out.append({"file": e["path"].name, "size": e["size"], "path": e["path"]})
    return out
