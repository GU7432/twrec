"""The upload queue, shared by every upload target (ia.py, youtube.py): uploading each recording to
each target that is on for its channel, checking afterwards that each target has it, and deleting
the local copy once all of them do."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from . import ia, youtube
from .config import TARGET_LABELS, Config, read_channel_opts
from .jobs import (
    _verify_queue,
    reset_uploading,
    job_targets,
    lock_path,
    needs_remux,
    pending_targets,
    prepare_job,
)
from .ia import file_md5
from .util import Stopped, check_stop, try_lock, unlock, write_json

log = logging.getLogger("twrec")

# Each target module has: problem(cfg) -> why it cannot upload now, or None;
# upload(cfg, job, state, media, progress, save) -> info to keep (raises on failure);
# verify(cfg, info) -> "ok" | "pending" | None (lookup failed) | ("reupload", why, replace) | ("problem", why);
# link(info); housekeeping(cfg, force); VERIFY_TIMES = (first check after upload, interval between checks).
# Optional: links(info) when an upload made several (YouTube: a file cut into parts); policy(cfg), the
# settings that UploadError.blocked refers to: a target blocked under other settings is tried again.
IMPL = {"ia": ia, "youtube": youtube}


def target_problem(cfg: Config, target: str) -> str | None:
    return IMPL[target].problem(cfg)


def target_link(target: str, info: dict) -> str:
    try:
        return IMPL[target].link(info)
    except (KeyError, TypeError):
        return ""


def target_links(target: str, info: dict) -> list[str]:
    try:
        links = getattr(IMPL[target], "links", None)
        return links(info) if links else [IMPL[target].link(info)]
    except (KeyError, TypeError):
        return []


def is_blocked(cfg: Config, target: str, state: dict) -> bool:
    """Whether a target failed in a way that retrying will not fix, under the settings it has now."""
    blocked = state.get("blocked")
    policy = getattr(IMPL.get(target), "policy", None)
    return bool(blocked) and policy is not None and blocked == policy(cfg)


def is_due(cfg: Config, target: str, state: dict, now: float, retry: bool = False) -> bool:
    """Whether an upload to a target that is pending is due: not if it failed, until its next try (with
    retry: right away), and not at all while it is blocked (unless retried by hand)."""
    if state.get("status") != "failed" or retry:
        return True
    if state.get("blocked"):
        return not is_blocked(cfg, target, state)
    return now >= state.get("next_try", 0)


def ready_targets(cfg: Config, warn: dict | None = None) -> list[str]:
    """The targets in use that can be uploaded to right now. With warn (a dict kept by the caller),
    logs once why a target cannot, and once when it can again."""
    out = []
    for t in cfg.targets:
        why = target_problem(cfg, t)
        if warn is not None and warn.get(t) != why:
            if why:
                log.warning("%s uploads waiting: %s", TARGET_LABELS[t], why)
            elif t in warn:
                log.info("%s uploads ready", TARGET_LABELS[t])
            warn[t] = why
        if not why:
            out.append(t)
    return out


def snapshot(job: dict) -> dict:
    """The job as kept in verify.json, to bring it back if a target has to be uploaded to again."""
    return {k: v for k, v in job.items() if k not in ("targets", "error")}


def process_job(cfg: Config, path: Path, progress, retry: bool = False, on_start=None,
                only: list[str] | None = None, opts: dict | None = None, on_hash=None) -> bool:
    """Process a single job: upload it to each target that is on for its channel, ready (see
    ready_targets) and in only (if given), and due; with retry, failed targets are retried even if
    their next try is not due yet. The job is done once it is uploaded to every target on for its
    channel. on_hash(job, size) is called right before computing MD5 (only when IA is due and the
    MD5 is not cached yet); on_start(job, size, target) is called right before each upload, when
    the job has its final file name and item. Returns True if anything was attempted (success or failure)."""
    lock = try_lock(lock_path(path))
    if lock is None:
        return False  # still recording, or another process is uploading it
    try:
        if not path.exists():
            return False  # deleted (`twrec delete`) after it was listed
        job = json.loads(path.read_text("utf-8"))
        if job.get("status") == "attention":
            return False  # only `twrec resolve` changes that, not even retry
        targets = job_targets(job)
        interrupted = reset_uploading(job)  # we hold the lock, so whoever was uploading it is gone
        if opts is None:
            opts = read_channel_opts(cfg.channels_file)
        active = cfg.channel_targets(job.get("login"), opts)
        ready = set(ready_targets(cfg))
        now = time.time()
        due = [t for t in pending_targets(job, active) if t in ready and (only is None or t in only)
               and is_due(cfg, t, targets.get(t, {}), now, retry)]
        finished = bool(active) and not pending_targets(job, active)
        if not due and not finished:
            # Nothing to upload now: only finalize and remux it, as with uploads off
            if "identifier" in job and "remuxed_from" not in job and not needs_remux(cfg, job):
                if interrupted:
                    write_json(path, job)
                return interrupted
            prepare_job(cfg, path, job, lock)
            return True
        media = prepare_job(cfg, path, job, lock)
        if media is None:
            return True
        st = media.stat()
        file_of = [media.name, st.st_size, st.st_mtime_ns]
        check_stop()
        if job.get("md5_of") != file_of:
            job.pop("md5", None)
            job.pop("md5_of", None)
        if "ia" in due and "md5" not in job:
            before_job = job["status"]
            job["status"] = "hashing"
            write_json(path, job)
            if on_hash:
                on_hash(job, st.st_size)
            try:
                job["md5"] = file_md5(media, progress=progress)
                job["md5_of"] = file_of
            except Stopped:
                log.info("Hashing of %s stopped; it starts again on the next run", media.name)
                raise
            finally:
                job["status"] = before_job
                write_json(path, job)
        check_stop()
        for t in due:
            upload_to(cfg, path, job, t, media, st.st_size, progress, on_start, file_of=file_of)
        if active and not pending_targets(job, active):
            path.unlink()  # done: verify.json keeps track of it from now on
            lock_path(path).unlink(missing_ok=True)
        return True
    finally:
        unlock(lock)


def upload_to(cfg: Config, path: Path, job: dict, target: str, media: Path, size: int, progress, on_start,
              file_of: list | None = None) -> bool:
    """Upload a prepared job to one target, with the job's lock held. Returns whether it worked."""
    check_stop()
    state = job["targets"].setdefault(target, {})
    before_state = state.get("status")
    before_job = job["status"]
    state["status"] = job["status"] = "uploading"
    write_json(path, job)
    if on_start:
        on_start(job, size, target)
    label = TARGET_LABELS[target]
    try:
        info = IMPL[target].upload(cfg, job, state, media, progress, lambda: write_json(path, job))
    except Stopped:  # twrec is stopping: not a failure, and it is uploaded again on the next run
        if before_state is None:
            state.pop("status", None)
            if not state:
                job["targets"].pop(target, None)
        else:
            state["status"] = before_state
        job["status"] = before_job
        write_json(path, job)
        log.info("%s upload of %s stopped; it starts again on the next run", label, media.name)
        raise
    except Exception as e:
        state["attempts"] = state.get("attempts", 0) + 1
        job["status"] = "ready"
        if blocked := getattr(e, "blocked", None):
            state.update(status="failed", error=str(e), blocked=blocked)
            state.pop("next_try", None)
            write_json(path, job)
            log.error("%s upload of %s blocked: %s (not retried automatically; the local file is kept)",
                      label, media.name, state["error"])
            return False
        delay = min(6 * 3600, 300 * 2 ** (state["attempts"] - 1))
        retry_at = getattr(e, "retry_at", None) or time.time() + delay
        state.update(status="failed", error=str(e) or repr(e), next_try=retry_at)
        state.pop("blocked", None)
        write_json(path, job)
        log.error("%s upload of %s failed: %s (retrying in %d min)", label, media.name, state["error"],
                  max(0, retry_at - time.time()) // 60)
        return False
    uploaded = time.time()
    job["targets"][target] = {"status": "done", "uploaded": uploaded, **info}
    job["status"] = "ready"
    write_json(path, job)
    record = {"time": datetime.now(timezone.utc).isoformat(), "target": target,
              "identifier": job["identifier"], "file": media.name, "size": size}
    if job.get("md5"):
        record["md5"] = job["md5"]
    if target == "ia" and info["file"] != media.name:  # "file" stays the local name: the status page matches it
        record["uploaded_as"] = info["file"]
    record.update({k: v for k, v in info.items() if k not in ("identifier", "file", "md5")})
    with open(cfg.base / "uploaded.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    first = IMPL[target].VERIFY_TIMES[0]
    if file_of is None:
        st = media.stat()
        file_of = [media.name, st.st_size, st.st_mtime_ns]

    def add(q):
        e = q.get(str(media)) or {"targets": {}}
        e.update(file_of=file_of, job_path=str(path), job=snapshot(job))
        if job.get("md5"):
            e["md5"] = job["md5"]
        e["targets"][target] = {**info, "uploaded": uploaded, "next_check": uploaded + first}
        q[str(media)] = e

    _verify_queue(cfg, add)
    return True


# ───────────────────────── Verify and delete ─────────────────────────


def is_uploaded_copy(media: Path, e: dict) -> bool:
    """Whether media still is the file that verify entry e was made for. If that one was removed by
    hand, another recording may be using its path now. When an MD5 is kept, it is only computed if
    size or mtime differ."""
    try:
        st = media.stat()
        sig = [media.name, st.st_size, st.st_mtime_ns]
        if sig in (e.get("file_of"), e.get("job", {}).get("md5_of")):
            return True
        return bool(e.get("md5")) and file_md5(media) == e["md5"]
    except FileNotFoundError:
        return False


def requeue(cfg: Config, key: str, e: dict, target: str, why: str, replace) -> bool:
    """Put a file back in the queue for one target, after that target turned out not to have it right.
    Returns False if its job is busy, so this has to wait."""
    job_path = Path(e["job_path"])
    lock = try_lock(lock_path(job_path))
    if lock is None:
        return False
    try:
        if job_path.exists():  # still being uploaded to another target
            job = json.loads(job_path.read_text("utf-8"))
        else:
            job = {**e["job"], "status": "ready",
                   "targets": {t: {"status": "done", **{k: v for k, v in v.items()
                                                        if k not in ("next_check", "verified", "problem")}}
                               for t, v in e["targets"].items() if t != target}}
        job_targets(job)[target] = {"status": "pending", "replace": replace, "error": why}
        write_json(job_path, job)
        log.info("Re-queued %s for %s upload", Path(key).name, TARGET_LABELS[target])
    finally:
        unlock(lock)
    return True


def maybe_verify(cfg: Config, check_now: bool = False) -> None:
    """Check with each target that it has what was uploaded to it. Re-queue the upload if it does not;
    once every target has it and no other upload is left, delete the local file after keep_hours
    (if delete_after_upload)."""
    now = time.time()
    for key, e in _verify_queue(cfg).items():
        check_stop()
        media = Path(key)
        for t, v in list(e["targets"].items()):
            check_stop()
            if v.get("verified") or v.get("problem") or t not in IMPL:
                continue
            if not check_now and now < v.get("next_check", 0):
                continue
            verdict = IMPL[t].verify(cfg, v)
            label = TARGET_LABELS[t]
            if verdict in ("pending", None):
                v["next_check"] = now + IMPL[t].VERIFY_TIMES[1]
                if verdict == "pending" and now - v["uploaded"] > max(cfg.keep_hours * 3600, 6 * 3600):
                    log.warning("%s still does not have %s ready; keeping the local file", label, media.name)
            elif verdict == "ok":
                v["verified"] = True
            elif verdict[0] == "problem":
                v["problem"] = verdict[1]
                log.error("%s: %s; keeping the local file (delete it with `twrec delete` once dealt with)",
                          media.name, verdict[1])
            else:  # reupload
                log.error("%s: %s", media.name, verdict[1])
                if not is_uploaded_copy(media, e):
                    log.warning("Not re-uploading %s: the uploaded file was removed or replaced", media.name)
                    _verify_queue(cfg, lambda q: q.pop(key, None))
                    break
                if not requeue(cfg, key, e, t, verdict[1], verdict[2]):
                    continue  # its job is busy: next time
                del e["targets"][t]
            _verify_queue(cfg, lambda q: q.__setitem__(key, e) if e["targets"] else q.pop(key, None))
        else:
            maybe_delete(cfg, key, e, now)


def maybe_delete(cfg: Config, key: str, e: dict, now: float) -> None:
    """Delete the local copy once every target has verified it, no upload is left and keep_hours passed."""
    targets = e["targets"].values()
    if not targets or not all(v.get("verified") for v in targets) or Path(e["job_path"]).exists():
        return
    media = Path(key)
    if not cfg.delete_after_upload:
        _verify_queue(cfg, lambda q: q.pop(key, None))
        return
    if now < max(v["uploaded"] for v in targets) + cfg.keep_hours * 3600:
        return
    if is_uploaded_copy(media, e):
        media.unlink(missing_ok=True)
        log.info("Deleted local copy (verified, kept %g h): %s", cfg.keep_hours, media.name)
    elif media.exists():
        log.warning("Not deleting %s: it is not the file that was uploaded", media.name)
    _verify_queue(cfg, lambda q: q.pop(key, None))


def housekeeping(cfg: Config, force: bool = False) -> None:
    """What targets do besides uploading (IA: derives), and verification; errors are logged."""
    for t in cfg.targets:
        check_stop()
        try:
            IMPL[t].housekeeping(cfg, force=force)
        except Stopped:
            raise
        except Exception:
            log.exception("Error in %s housekeeping", TARGET_LABELS[t])
    check_stop()
    try:
        maybe_verify(cfg, check_now=force)
    except Stopped:
        raise
    except Exception:
        log.exception("Error while checking the verify queue")
