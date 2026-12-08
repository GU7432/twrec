"""Command line interface."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from .config import (
    DEFAULT_CONFIG,
    TARGET_LABELS,
    TARGETS,
    Config,
    MASTER,
    SWITCHES,
    add_channels,
    format_channels,
    off_token,
    parse_login,
    read_channel_opts,
    remove_channels,
    set_channel_upload,
)
from .jobs import (
    DATE_RE,
    Interrupted,
    _derive_queue,
    _verify_queue,
    delete_entries,
    describe_targets,
    job_view,
    list_jobs,
    local_files,
    resolve_job,
    verify_view,
    watcher_pid,
)
from .douyin import Douyin, describe, is_douyin
from .recorder import Twitch, Watcher
from .stopping import (
    cli_stopping,
    describe_leftover,
    describe_stopping,
    leftover_processes,
    stop_leftovers,
    stop_watcher,
)
from .upload import housekeeping, is_blocked, process_job, ready_targets, target_problem
from .util import RateTracker, Stopped, check_stop, hms, human
from .web import parse_listen, serve_web
from .web_control import ensure_web_token, rotate_web_token


def cmd_init(args) -> None:
    cfg_path = Path(args.config)
    if cfg_path.exists():
        print(f"{cfg_path} already exists, not overwritten")
    else:
        cfg_path.write_text(DEFAULT_CONFIG, "utf-8")
        print(f"Created {cfg_path}; fill in your IA keys")
    ch = cfg_path.resolve().parent / "channels.txt"
    if not ch.exists():
        ch.write_text("# One channel per line, as <platform>:<id>: twitch:<login> or douyin:<room number>\n"
                      "# (`twrec add` also takes URLs and bare Twitch logins, and writes them this way)\n", "utf-8")
        print(f"Created {ch}")


def cmd_add(args) -> None:
    cfg = Config(Path(args.config))
    off = {n for n in SWITCHES if getattr(args, f"no_{n}", False)}
    added, already, invalid = add_channels(cfg.channels_file, args.channels, off)
    for c in invalid:
        print(f"Invalid channel: {c}")
    for login in already:
        print(f"Already listed: {login}")
    if added:
        off_toks = [off_token(n) for n in SWITCHES if n in off]
        print("Added: " + ", ".join(added) + (f" ({', '.join(off_toks)})" if off_toks else "")
              + " (a running watcher picks this up on its next check)")


def cmd_rm(args) -> None:
    cfg = Config(Path(args.config))
    if not cfg.channels_file.exists():
        return
    removed = remove_channels(cfg.channels_file, args.channels)
    print("Removed: " + (", ".join(removed) or "(none)") + " (recordings in progress are not interrupted)")


def cmd_fmt_channels(args) -> None:
    cfg = Config(Path(args.config))
    changes = format_channels(cfg.channels_file, write=args.write)
    if not changes:
        print(f"{cfg.channels_file}: already in the <platform>:<id> format, nothing to change")
        return
    for n, before, after in changes:
        print(f"{n:>4}  - {before}\n      + {after}")
    if args.write:
        print(f"\nRewrote {len(changes)} line(s) of {cfg.channels_file} (the old file is kept as "
              f"{cfg.channels_file.name}.bak; a running watcher picks this up on its next check)")
    else:
        print(f"\n{len(changes)} line(s) would change; nothing written. Run again with --write to rewrite "
              f"{cfg.channels_file.name} (the old file is kept as {cfg.channels_file.name}.bak)")


SWITCH_LABELS = {MASTER: "upload", **TARGET_LABELS}


def config_switches(cfg: Config) -> dict[str, bool]:
    """The switches in config.toml: the master switch `upload`, and each target's `enabled`."""
    return {MASTER: cfg.upload, **{t: t in cfg.targets for t in TARGETS}}


def channel_note(cfg: Config, login: str, opts: dict) -> str:
    """The channel's switches that are off, e.g. ' (upload off)' or ' (YouTube off)'; '' if none is."""
    sw = cfg.channel_switches(login, opts)
    off = [f"{SWITCH_LABELS[n]} off" for n in SWITCHES if not sw[n]]
    return f" ({', '.join(off)})" if off else ""


def describe_switches(sw: dict[str, bool]) -> str:
    return " · ".join(f"{SWITCH_LABELS[n]} {'on' if sw[n] else 'off'}" for n in SWITCHES)


def cmd_ls(args) -> None:
    cfg = Config(Path(args.config))
    opts = read_channel_opts(cfg.channels_file)
    if not opts:
        print("No channels (add some with `twrec add`)")
        return
    width = max(20, *(len(c) for c in opts))
    print(f"config.toml: {describe_switches(config_switches(cfg))}\n")
    print(f"{'CHANNEL':<{width}}  " + "  ".join(f"{SWITCH_LABELS[n]:<7}" for n in SWITCHES) + "  UPLOADS TO")
    for c in opts:
        sw = cfg.channel_switches(c, opts)
        to = ", ".join(TARGET_LABELS[t] for t in cfg.channel_targets(c, opts)) or "nowhere (kept locally)"
        print(f"{c:<{width}}  " + "  ".join(f"{'on' if sw[n] else 'off':<7}" for n in SWITCHES) + f"  {to}")


def match_target(entry: dict, target: str) -> bool:
    """TARGET is a date (YYYY-MM-DD), a date range (FROM..TO, either end may be empty), or a file name (with or without extension)."""
    if ".." in target:
        lo, _, hi = target.partition("..")
        if all(not x or DATE_RE.fullmatch(x) for x in (lo, hi)):
            return (not lo or entry["date"] >= lo) and (not hi or entry["date"] <= hi)
    if DATE_RE.fullmatch(target):
        return entry["date"] == target
    return target in (entry["path"].name, entry["path"].stem)


def print_files(entries: list[dict]) -> None:
    login = None
    for e in entries:
        if e["login"] != login:
            login = e["login"]
            print(f"{login}")
        ident = f"  → {e['identifier']}" if e["identifier"] else ""
        print(f"  {e['date']}  {e['path'].name:<36} {human(e['size']):>10}  {e['status']}{ident}")
        if e["status"] == "attention":
            print(f"      {e['job'].get('error', '')}")
        elif e["targets"]:
            print(f"      {describe_targets(e['targets'])}")


def cmd_files(args) -> None:
    cfg = Config(Path(args.config))
    logins = {l for c in args.channels if (l := parse_login(c))}
    entries = [e for e in local_files(cfg) if (not logins or e["login"] in logins)
               and (not args.date or match_target(e, args.date))]
    if not entries:
        print("No recordings on disk" + (" matching that" if logins or args.date else ""))
        return
    print_files(entries)
    print(f"\n{len(entries)} file(s), {human(sum(e['size'] for e in entries))}")


def cmd_delete(args) -> None:
    cfg = Config(Path(args.config))
    login = parse_login(args.channel)
    entries = [e for e in local_files(cfg) if e["login"] == login
               and any(match_target(e, t) for t in args.targets)]
    if not entries:
        sys.exit(f"Nothing matches for {login}: {' '.join(args.targets)} (see `twrec files {login}`)")
    print_files(entries)
    print(f"\n{len(entries)} file(s), {human(sum(e['size'] for e in entries))} — local files only; IA is not touched")
    not_uploaded = [e for e in entries if e["job"] and e["status"] != "missing"]
    if not_uploaded:
        print(f"Warning: {len(not_uploaded)} of them are not uploaded everywhere yet and will be lost")
    if args.dry_run:
        return
    if not args.yes:
        try:
            if input("Delete these? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Cancelled")
                return
        except EOFError:
            print("Cancelled (use -y to skip the prompt)")
            return
    deleted, skipped = delete_entries(cfg, entries)
    for e, err in skipped:
        print(f"  skipped {e['path'].name}: {err}")
    print(f"Deleted {len(deleted)} file(s)")


def cmd_resolve(args) -> None:
    cfg = Config(Path(args.config))
    path = Path(args.file).resolve()
    found = [e for e in local_files(cfg) if e["job"] and e["job"].get("status") == "attention"
             and (e["path"] == path or args.file in (e["path"].name, e["path"].stem))]
    if not found:
        sys.exit(f"No file that needs attention matches {args.file} (see `twrec status`)")
    if len(found) > 1:
        sys.exit("Several files match, give the path instead:\n" + "\n".join(f"  {e['path']}" for e in found))
    ts = found[0]["path"]
    with cli_stopping():
        try:
            media = resolve_job(cfg, found[0]["job_path"], mp4=Path(args.use) if args.use else None,
                                upload_ts=args.upload_ts)
        except Stopped:
            sys.exit("Stopped")
        except (OSError, ValueError, LookupError, Interrupted) as e:
            sys.exit(f"{ts.name}: {e}")
    print(f"Resolved: {media.name} is uploaded as usual if uploads are on (by `twrec run` or `twrec upload`)")
    if args.use and ts.exists():
        print(f"The original is kept; delete it yourself once the mp4 is fine: {ts}")


def cmd_set_upload(args) -> None:
    """set-upload [upload|ia|youtube] on|off CHANNEL...: one switch, the master switch by default."""
    words = list(args.words)
    switch = words.pop(0).lower() if words and words[0].lower() in SWITCHES else MASTER
    if len(words) < 2 or words[0].lower() not in ("on", "off"):
        sys.exit(f"usage: twrec set-upload [{'|'.join(SWITCHES)}] on|off CHANNEL...")
    on = words.pop(0).lower() == "on"
    cfg = Config(Path(args.config))
    opts = read_channel_opts(cfg.channels_file)
    targets = {l for c in words if (l := parse_login(c))}
    for t in sorted(targets - set(opts)):
        print(f"Not in channel list: {t}")
    changed = set_channel_upload(cfg.channels_file, targets & set(opts), on, switch)
    new = read_channel_opts(cfg.channels_file)
    for t in sorted(targets & set(opts)):
        to = ", ".join(TARGET_LABELS[x] for x in cfg.channel_targets(t, new)) or "nowhere (kept locally)"
        print(f"{t}: {SWITCH_LABELS[switch]} {'on' if on else 'off'}" + ("" if t in changed else " (unchanged)")
              + f"; uploads to: {to}")
    if not config_switches(cfg)[switch]:
        print(f"Note: {SWITCH_LABELS[switch]} is off in {cfg.path.name}, which applies to every channel")
    if changed:
        print("A running watcher applies this immediately" + (
            "; files kept locally will start uploading" if on else
            "; the current upload finishes" + ("; later files are kept locally" if switch == MASTER
                                               else "; later files are not uploaded there")))


def cmd_auth(args) -> None:
    cfg = Config(Path(args.config))
    if args.target == "youtube":
        from .youtube import authorize
        authorize(cfg, args.port)
        return
    if args.target == "ia":
        print("IA uses keys, not a login: put access_key and secret_key from "
              "https://archive.org/account/s3.php in the [ia] section of the config")
        return
    print(f"config.toml: {describe_switches(config_switches(cfg))}")
    for t in TARGETS:
        why = target_problem(cfg, t)
        state = f"off ([{t}] enabled = false)" if t not in cfg.targets else (f"waiting: {why}" if why else "ready")
        extra = ""
        if t == "youtube" and not why:
            from .youtube import read_token
            tok = read_token(cfg) or {}
            if tok.get("channel_title"):
                extra = f" (channel \"{tok['channel_title']}\")"
        print(f"{TARGET_LABELS[t]:<8} {state}{extra}")


def cmd_check(args) -> None:
    cfg = Config(Path(args.config))
    logins = [parse_login(c) for c in args.channels] if args.channels else cfg.channels()
    logins = [l for l in logins if l]
    tw = [l for l in logins if not is_douyin(l)]
    dy = [l for l in logins if is_douyin(l)]
    live = Twitch(cfg.auth_token).check(tw) if tw else {}
    if dy:
        live.update(Douyin(cfg.douyin_interval, cfg.douyin_quality, cfg.douyin_min_height).check(dy, force=True))
    for login in logins:
        if login not in live:
            print(f"? {login:<20} could not be checked (see the warning above)")
        elif s := live[login]:
            if s.get("candidates"):  # Douyin
                best = s["candidates"][0]
                print(f"● {login:<20} live  {s['display_name']}: {s['title']}  (best stream: {describe(best)})")
            else:
                print(f"● {login:<20} live  {s['title']}  [{s['game']}]  since {s['created_at']}")
        else:
            print(f"○ {login:<20} offline")


def cmd_status(args) -> None:
    cfg = Config(Path(args.config))
    pid = watcher_pid(cfg)
    state = {}
    if pid:
        try:
            state = json.loads(cfg.state_file.read_text())
        except (OSError, ValueError):
            pass
    if pid and state.get("stopping"):
        print(f"Watcher: stopping (pid {pid}): {describe_stopping(state['stopping'])}")
    elif pid:
        ago = time.time() - state.get("last_check", time.time())
        on = state.get("targets", ["ia"] if state.get("upload_enabled") else [])  # older state.json: IA only
        print(f"Watcher: running (pid {pid}), last check {int(ago)}s ago, "
              f"uploading to: {', '.join(TARGET_LABELS.get(t, t) for t in on) or 'nowhere (uploads off)'}")
    else:
        print("Watcher: not running (start with `twrec run`)")
    print(f"config.toml: {describe_switches(config_switches(cfg))}")
    for t in cfg.targets:
        if why := target_problem(cfg, t):
            print(f"{TARGET_LABELS[t]} uploads waiting: {why}")
    if left := leftover_processes(cfg):
        print("\n".join(describe_leftover(p) for p in left) + "\n  Stop them with `twrec stop --leftovers`")
    print()
    opts = read_channel_opts(cfg.channels_file)
    chans = state.get("channels") or {c: {} for c in opts}
    for login, c in chans.items():
        login = login + channel_note(cfg, login, opts)
        if c.get("recording"):
            f = Path(c["recording"])
            size = f.stat().st_size if f.exists() else 0
            dur = hms(time.time() - (c.get("rec_started") or time.time()))
            overlap = " (segments overlapping)" if c.get("segments", 0) > 1 else ""
            print(f"  ● REC  {login:<20} {dur}  segment {human(size):>10}  {c.get('title', '')}{overlap}")
        elif c.get("live"):
            print(f"  ● LIVE {login:<20} (waiting to record) {c.get('title', '')}")
        elif pid:
            print(f"  ○      {login:<20} offline")
        else:
            print(f"  ?      {login}")
    up = state.get("upload")
    jobs = []
    for _, j in list_jobs(cfg):
        active = cfg.channel_targets(j.get("login"), opts)
        jobs.append((j, active, *job_view(j, active)))
    print()
    if up and up.get("total"):
        pct = 100 * up["sent"] / up["total"]
        if up.get("phase") == "hashing":
            filled = max(0, min(20, int(round(pct / 5))))
            bar = "█" * filled + "░" * (20 - filled)
            rate = up.get("rate")
            speed = f"  {human(rate)}/s" if rate and rate > 0 else ""
            print(f"Preparing (MD5): {up['file']}  [{bar}]  {pct:.1f}%  ({human(up['sent'])} / {human(up['total'])}){speed}")
        elif up.get("phase") == "preparing":
            print(f"Preparing YouTube part {up.get('part')}: {up['file']}  {pct:.1f}%  "
                  f"(~{human(up['sent'])} / ~{human(up['total'])})")
        else:
            target = up.get("target", "ia")
            where = f"archive.org/details/{up['identifier']}" if target == "ia" else TARGET_LABELS.get(target, target)
            about = ""
            if up.get("part"):  # a file too long for one video: the size of a part is only known at its end
                where += f" (part {up['part']})"
                about = "~"
            print(f"Uploading: {up['file']}  {pct:.1f}%  ({human(up['sent'])} / {about}{human(up['total'])})  → {where}")
    current = [x for x in jobs if up and x[0].get("file") == up.get("file")]
    held = [x for x in jobs if x[2] == "held"]
    active = [x for x in jobs if x[2] in ("queued", "remuxing", "hashing", "uploading") and x not in current]
    waiting = [x for x in active if x[1]]
    finishing = [x for x in active if not x[1]]  # uploads were turned off, but this step still finishes
    failed = [x for x in jobs if x[2] == "failed"]
    attention = [x[0] for x in jobs if x[2] == "attention"]
    blocked = [(j, t) for j, _, _, per in jobs for t in per if t.get("status") == "failed" and is_blocked(cfg, t["target"], t)]
    if attention:
        print(f"Needs attention (not uploaded, see `twrec resolve -h`): {len(attention)}")
    for j in attention:
        print(f"  ! {j['file']}  {j.get('error', '')}")
    if blocked:
        print(f"Blocked, not retried by itself (change the settings, or `twrec upload --retry`): {len(blocked)}")
    for j, t in blocked:
        print(f"  ! {j['file']}  {TARGET_LABELS.get(t['target'], t['target'])}: {t.get('error', '')}")
    retrying = [x for x in failed if any(t.get("status") == "failed" and not is_blocked(cfg, t["target"], t)
                                         for t in x[3])]
    print(f"Queued: {len(waiting)}, failed (will retry): {len(retrying)}, held locally (upload off): {len(held)}")
    for j, _, st, per in waiting:
        st_note = f"  ({st})" if st in ("remuxing", "hashing", "uploading") else ""
        print(f"  · {j['file']}  → {j.get('identifier', '?')}{st_note}" + (f"  [{describe_targets(per)}]" if per else ""))
    pending = _derive_queue(cfg) if cfg.base.exists() else {}
    for ident, last in pending.items():
        wait = max(0, int(cfg.ia_derive_delay - (time.time() - last)))
        print(f"  ◇ {ident} awaiting derive ({'waiting for other files' if wait == 0 else f'in {wait // 60} min'})")
    for key, e in (_verify_queue(cfg) if cfg.base.exists() else {}).items():
        if Path(e["job_path"]).exists():
            continue  # still has uploads to do: listed above
        status, per = verify_view(cfg, e)
        mark = "!" if "problem" in status else "✓" if "auto-delete" in status else "?"
        print(f"  {mark} {Path(key).name}  {status}  [{describe_targets(per)}]")
    for j, _, _, per in failed:
        for t in per:
            if t.get("status") != "failed" or is_blocked(cfg, t["target"], t):
                continue
            mins = max(0, int((t.get("next_try", 0) - time.time()) / 60))
            print(f"  ✗ {j['file']}  {TARGET_LABELS.get(t['target'], t['target'])} failed {t.get('attempts')} "
                  f"time(s), retrying in {mins} min: {str(t.get('error', ''))[:160]}")
    for j, *_ in finishing:
        print(f"  … {j['file']}  ({j['status']}; uploads off for {j.get('login')})")
    for j, *_ in held:
        print(f"  ‖ {j['file']}  (uploads off for {j.get('login')})")


def cmd_stop(args) -> None:
    cfg = Config(Path(args.config))
    if args.leftovers:
        stop_leftovers(cfg)
    else:
        stop_watcher(cfg, now=args.now)


def cmd_upload(args) -> None:
    """Upload pending files without watching (pairs with `run --no-upload`)."""
    cfg = Config(Path(args.config))
    if not cfg.upload:
        sys.exit(f"Uploads are off in {cfg.path.name} (upload = false)")
    only = [t for t in cfg.targets if not getattr(args, f"no_{t}", False)]
    ready = [t for t in ready_targets(cfg, {}) if t in only]
    if not ready:
        sys.exit("Nothing can be uploaded: " + ("; ".join(
            f"{TARGET_LABELS[t]}: {target_problem(cfg, t) or 'ready'}" for t in only)
            or "every upload target is off"))

    tracker = RateTracker()
    printed_progress = False
    step = [None]  # (phase, part) of a file that is too long for YouTube: preparing or uploading part 1/2 etc.

    def progress(sent, total, phase=None, part=None):
        nonlocal printed_progress
        if phase and step[0] != (phase, part):
            step[0] = (phase, part)
            if printed_progress:
                print()
                printed_progress = False
            tracker.reset()
            print(f"  {'Preparing' if phase == 'preparing' else 'Uploading'} part {part}")
        pct = 100 * sent / total if total else 100.0
        rate = tracker.update(sent)
        speed = f"  {human(rate)}/s" if rate and rate > 0 else ""
        print(f"\r  {pct:5.1f}%  {human(sent)} / {human(total)}{speed}", end="", flush=True)
        printed_progress = True

    def on_hash(job, size):
        nonlocal printed_progress
        if printed_progress:
            print()
            printed_progress = False
        tracker.reset()
        print(f"Preparing (MD5): {job['file']} ({human(size)})")

    def on_start(job, size, target):
        nonlocal printed_progress
        if printed_progress:
            print()
            printed_progress = False
        tracker.reset()
        step[0] = None
        print(f"{job['file']} → {TARGET_LABELS[target]}")

    opts = read_channel_opts(cfg.channels_file)
    with cli_stopping():
        try:
            for path, job in list_jobs(cfg):
                check_stop()
                # Never write `job` back here: it was read without the lock, and the watcher may have finished it since
                if process_job(cfg, path, progress, retry=args.retry, on_start=on_start,
                               on_hash=on_hash, only=only, opts=opts):
                    if printed_progress:
                        print()
                        printed_progress = False
            check_stop()
            housekeeping(cfg, force=True)  # derive now for items with nothing left to upload, and verify
        except Stopped:
            print("\nStopped")
            return
    if n := sum(job.get("status") == "attention" for _, job in list_jobs(cfg)):
        print(f"{n} file(s) need attention and were not uploaded (see `twrec status`)")


def cmd_web_token(args) -> None:
    cfg = Config(Path(args.config))
    if args.rotate:
        tok = rotate_web_token(cfg)
        print(tok)
        print(f"Rotated {cfg.web_token_file} (0600); all existing browser sessions are now signed out.",
              file=sys.stderr)
    else:
        existed = cfg.web_token_file.exists()
        tok = ensure_web_token(cfg)
        print(tok)
        if not existed:
            print(f"Created {cfg.web_token_file} (0600).", file=sys.stderr)


def cmd_run(args) -> None:
    if args.control and not args.web:
        sys.exit("--control requires --web")
    cfg = Config(Path(args.config))
    control = True if args.control else None
    Watcher(cfg, not args.no_upload, skip=[t for t in TARGETS if getattr(args, f"no_{t}")]).run(
        args.web, web_control=control
    )


def main() -> None:
    p = argparse.ArgumentParser(prog="twrec", description="Record Twitch and Douyin live streams and upload them to the Internet Archive and/or YouTube")
    p.add_argument("-c", "--config", default="config.toml", help="config file path (default: ./config.toml)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create config.toml and channels.txt").set_defaults(fn=cmd_init)
    r = sub.add_parser("run", help="watch and record (foreground; stop with q, Ctrl+C or `twrec stop`)")
    r.add_argument("--no-upload", action="store_true", help="record only, do not upload (master switch for this run)")
    for t in TARGETS:
        r.add_argument(f"--no-{t}", action="store_true", help=f"do not upload to {TARGET_LABELS[t]} in this run")
    r.add_argument("--web", metavar="[HOST:]PORT", help="also serve the status page, e.g. 8787 (binds 127.0.0.1 by default)")
    r.add_argument("--control", action="store_true",
                   help="enable web control mode for this run (requires login; overrides [web] control)")
    r.set_defaults(fn=cmd_run)
    sub.add_parser("status", help="show watcher/recording/upload status").set_defaults(fn=cmd_status)
    st = sub.add_parser("stop", help="stop the running `twrec run` cleanly (like Ctrl+C or q in its terminal)")
    how = st.add_mutually_exclusive_group()
    how.add_argument("--now", action="store_true", help="do not wait for streamlink to clean up (like pressing Ctrl+C twice)")
    how.add_argument("--leftovers", action="store_true",
                     help="stop streamlink/ffmpeg processes left behind by an earlier twrec run (e.g. after kill -9)")
    st.set_defaults(fn=cmd_stop)
    a = sub.add_parser("add", help="add channels")
    a.add_argument("channels", nargs="+")
    a.add_argument("--no-upload", action="store_true", help="master switch off: record only, keep the files")
    for t in TARGETS:
        a.add_argument(f"--no-{t}", action="store_true", help=f"do not upload these channels to {TARGET_LABELS[t]}")
    a.set_defaults(fn=cmd_add)
    s = sub.add_parser("set-upload", help="turn one upload switch on/off per channel: "
                       f"set-upload [{'|'.join(SWITCHES)}] on|off CHANNEL...",
                       usage=f"twrec set-upload [{'|'.join(SWITCHES)}] on|off CHANNEL...",
                       description="Each channel has its own switches: upload (the master switch; the default "
                       "here) and one per target. They are independent: turning one on or off leaves the others.")
    s.add_argument("words", nargs="+", metavar=f"[{'|'.join(SWITCHES)}] on|off CHANNEL")
    s.set_defaults(fn=cmd_set_upload)
    au = sub.add_parser("auth", help="show which upload targets are ready, or authorize one: auth youtube")
    au.add_argument("target", nargs="?", choices=TARGETS)
    au.add_argument("--port", type=int, default=0,
                    help="port for the OAuth redirect on 127.0.0.1 (default: any free one), e.g. for SSH forwarding")
    au.set_defaults(fn=cmd_auth)
    d = sub.add_parser("rm", help="remove channels")
    d.add_argument("channels", nargs="+")
    d.set_defaults(fn=cmd_rm)
    sub.add_parser("ls", help="list channels").set_defaults(fn=cmd_ls)
    fc = sub.add_parser("fmt-channels", help="rewrite channels.txt in the <platform>:<id> format "
                        "(twitch:foo, douyin:123); shows the changes only, unless --write")
    fc.add_argument("--write", action="store_true", help="rewrite the file (the old one is kept as channels.txt.bak)")
    fc.set_defaults(fn=cmd_fmt_channels)
    f = sub.add_parser("files", help="list recordings on disk with their upload state")
    f.add_argument("channels", nargs="*")
    f.add_argument("--date", metavar="DATE", help="only this date (YYYY-MM-DD) or range (FROM..TO)")
    f.set_defaults(fn=cmd_files)
    x = sub.add_parser("delete", help="delete local recordings: delete CHANNEL DATE|FROM..TO|FILE...")
    x.add_argument("channel")
    x.add_argument("targets", nargs="+", metavar="TARGET",
                   help="date YYYY-MM-DD, range FROM..TO (either end may be empty), or file name")
    x.add_argument("-n", "--dry-run", action="store_true", help="only show what would be deleted")
    x.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    x.set_defaults(fn=cmd_delete)
    v = sub.add_parser("resolve", help="deal with a recording that needs attention because its mp4 remux failed")
    v.add_argument("file", help="file name (with or without extension) or path, as shown by `twrec status`")
    how = v.add_mutually_exclusive_group(required=True)
    how.add_argument("--retry", action="store_true", help="remux and check it again now")
    how.add_argument("--use", metavar="MP4", help="use this mp4 instead (copied; the .ts is kept). You must make "
                     "sure that it is complete: it is only checked to have video and audio")
    how.add_argument("--upload-ts", action="store_true", help="upload the recording (.ts or .flv) itself")
    v.set_defaults(fn=cmd_resolve)
    c = sub.add_parser("check", help="check who is live now (no recording)")
    c.add_argument("channels", nargs="*")
    c.set_defaults(fn=cmd_check)
    u = sub.add_parser("upload", help="process the upload queue only (no watching)")
    u.add_argument("--retry", action="store_true", help="retry failed jobs immediately too")
    for t in TARGETS:
        u.add_argument(f"--no-{t}", action="store_true", help=f"do not upload to {TARGET_LABELS[t]} now")
    u.set_defaults(fn=cmd_upload)
    w = sub.add_parser("web", help="serve the status page (read-only by default; add --control to allow changes)")
    w.add_argument("listen", nargs="?", default="8787", metavar="[HOST:]PORT",
                   help="default: 127.0.0.1:8787")
    w.add_argument("--control", action="store_true",
                   help="enable web control mode (requires login; overrides [web] control)")
    w.set_defaults(fn=lambda a: serve_web(Config(Path(a.config)), *parse_listen(a.listen),
                                          control=True if a.control else None))
    wt = sub.add_parser("web-token", help="show or rotate the web control token (web_token)")
    wt.add_argument("--rotate", action="store_true",
                    help="generate a new token (invalidates all existing browser sessions)")
    wt.set_defaults(fn=cmd_web_token)
    args = p.parse_args()

    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if args.cmd == "run" or (args.cmd == "web" and Path(args.config).resolve().exists()):
        handlers.append(logging.FileHandler(Path(args.config).resolve().parent / "twrec.log",
                                            encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S", handlers=handlers)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    args.fn(args)
