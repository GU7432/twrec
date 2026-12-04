"""Command line interface."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from .config import (
    Config,
    DEFAULT_CONFIG,
    NO_UPLOAD,
    parse_channel_line,
    parse_login,
    read_channel_opts,
    set_channel_upload,
)
from .ia import ia_ready, maybe_derive, maybe_verify, process_job
from .jobs import (
    DATE_RE,
    Interrupted,
    _derive_queue,
    _verify_queue,
    delete_entry,
    is_held,
    list_jobs,
    local_files,
    resolve_job,
    watcher_pid,
)
from .recorder import Twitch, Watcher
from .stopping import (
    cli_stopping,
    describe_leftover,
    describe_stopping,
    leftover_processes,
    stop_leftovers,
    stop_watcher,
)
from .util import Stopped, check_stop, hms, human
from .web import parse_listen, serve_web


def cmd_init(args) -> None:
    cfg_path = Path(args.config)
    if cfg_path.exists():
        print(f"{cfg_path} already exists, not overwritten")
    else:
        cfg_path.write_text(DEFAULT_CONFIG, "utf-8")
        print(f"Created {cfg_path}; fill in your IA keys")
    ch = cfg_path.resolve().parent / "channels.txt"
    if not ch.exists():
        ch.write_text("# One Twitch channel per line (login name or URL)\n", "utf-8")
        print(f"Created {ch}")


def cmd_add(args) -> None:
    cfg = Config(Path(args.config))
    current = cfg.channels()
    new = []
    for c in args.channels:
        login = parse_login(c)
        if not login:
            print(f"Invalid channel: {c}")
        elif login in current or login in new:
            print(f"Already listed: {login}")
        else:
            new.append(login)
    if new:
        text = cfg.channels_file.read_text("utf-8") if cfg.channels_file.exists() else ""
        if text and not text.endswith("\n"):
            text += "\n"
        suffix = f" {NO_UPLOAD}" if args.no_upload else ""
        cfg.channels_file.write_text(text + "".join(f"{l}{suffix}\n" for l in new), "utf-8")
        print("Added: " + ", ".join(new) + (" (no upload)" if args.no_upload else "")
              + " (a running watcher picks this up on its next check)")


def cmd_rm(args) -> None:
    cfg = Config(Path(args.config))
    targets = {parse_login(c) for c in args.channels}
    if not cfg.channels_file.exists():
        return
    kept, removed = [], []
    for line in cfg.channels_file.read_text("utf-8").splitlines():
        c = parse_channel_line(line)
        login = c[0] if c else None
        if login in targets:
            removed.append(login)
        else:
            kept.append(line)
    cfg.channels_file.write_text("\n".join(kept) + "\n", "utf-8")
    print("Removed: " + (", ".join(removed) or "(none)") + " (recordings in progress are not interrupted)")


def cmd_ls(args) -> None:
    cfg = Config(Path(args.config))
    for c, up in read_channel_opts(cfg.channels_file).items():
        print(c if up else f"{c}  (no upload)")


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
    not_on_ia = [e for e in entries if e["job"] and e["status"] != "missing"]
    if not_on_ia:
        print(f"Warning: {len(not_on_ia)} of them are not uploaded to IA yet and will be lost")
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
    deleted = 0
    for e in entries:
        err = delete_entry(e)
        if err:
            print(f"  skipped {e['path'].name}: {err}")
        else:
            deleted += 1
    gone = {str(e["path"]) for e in entries if not e["path"].exists()}
    if gone and cfg.base.exists():  # drop verify entries of deleted uploaded files
        _verify_queue(cfg, lambda q: [q.pop(k) for k in list(q) if str(Path(k).resolve()) in gone])
    print(f"Deleted {deleted} file(s)")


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
    cfg = Config(Path(args.config))
    opts = read_channel_opts(cfg.channels_file)
    targets = {l for c in args.channels if (l := parse_login(c))}
    for t in sorted(targets - set(opts)):
        print(f"Not in channel list: {t}")
    on = args.state == "on"
    changed = set_channel_upload(cfg.channels_file, targets & set(opts), on)
    for t in sorted(targets & set(opts)):
        print(f"{t}: upload {'on' if on else 'off'}" + ("" if t in changed else " (unchanged)"))
    if changed:
        print("A running watcher applies this immediately" + (
            "; files kept locally will start uploading" if on else
            "; the current upload finishes, later files stay local"))


def cmd_check(args) -> None:
    cfg = Config(Path(args.config))
    logins = [parse_login(c) for c in args.channels] if args.channels else cfg.channels()
    logins = [l for l in logins if l]
    for login, s in Twitch(cfg.auth_token).check(logins).items():
        if s:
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
        print(f"Watcher: running (pid {pid}), last check {int(ago)}s ago, "
              f"IA upload: {'on' if state.get('upload_enabled') else 'off'}")
    else:
        print("Watcher: not running (start with `twrec run`)")
    if left := leftover_processes(cfg):
        print("\n".join(describe_leftover(p) for p in left) + "\n  Stop them with `twrec stop --leftovers`")
    print()
    opts = read_channel_opts(cfg.channels_file)
    chans = state.get("channels") or {c: {} for c in opts}
    for login, c in chans.items():
        login = login if opts.get(login, True) else f"{login} (no upload)"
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
    jobs = list_jobs(cfg)
    print()
    if up and up.get("total"):
        pct = 100 * up["sent"] / up["total"]
        print(f"Uploading: {up['file']}  {pct:.1f}%  ({human(up['sent'])} / {human(up['total'])})"
              f"  → archive.org/details/{up['identifier']}")
    held = [j for _, j in jobs if is_held(j, opts.get(j.get("login"), True))]
    active = [j for _, j in jobs if j.get("status") in ("ready", "remuxing", "uploading")
              and not (up and j.get("file") == up.get("file")) and j not in held]
    waiting = [j for j in active if opts.get(j.get("login"), True)]
    finishing = [j for j in active if j not in waiting]  # uploads were turned off, but this step still finishes
    failed = [j for _, j in jobs if j.get("status") == "failed" and j not in held]
    attention = [j for _, j in jobs if j.get("status") == "attention"]
    if attention:
        print(f"Needs attention (not uploaded, see `twrec resolve -h`): {len(attention)}")
    for j in attention:
        print(f"  ! {j['file']}  {j.get('error', '')}")
    print(f"Queued: {len(waiting)}, failed (will retry): {len(failed)}, held locally (upload off): {len(held)}")
    for j in waiting:
        print(f"  · {j['file']}  → {j.get('identifier', '?')}")
    pending = _derive_queue(cfg) if cfg.base.exists() else {}
    for ident, last in pending.items():
        wait = max(0, int(cfg.ia_derive_delay - (time.time() - last)))
        print(f"  ◇ {ident} awaiting derive ({'waiting for other files' if wait == 0 else f'in {wait // 60} min'})")
    for key, e in (_verify_queue(cfg) if cfg.base.exists() else {}).items():
        if e.get("verified"):
            hrs = max(0, (e["uploaded"] + cfg.ia_keep_hours * 3600 - time.time()) / 3600)
            print(f"  ✓ {e['file']}  MD5 verified, local copy deleted in {hrs:.1f} h")
        else:
            print(f"  ? {e['file']}  uploaded, waiting for IA to list it to verify MD5")
    for j in failed:
        mins = max(0, int((j.get("next_try", 0) - time.time()) / 60))
        print(f"  ✗ {j['file']}  failed {j.get('attempts')} time(s), retrying in {mins} min: "
              f"{str(j.get('error', ''))[:120]}")
    for j in finishing:
        print(f"  … {j['file']}  ({j['status']}; uploads off for {j.get('login')})")
    for j in held:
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
    if not ia_ready(cfg):
        sys.exit(1)

    def progress(sent, total):
        print(f"\r  {100 * sent / total:5.1f}%  {human(sent)} / {human(total)}", end="", flush=True)

    opts = read_channel_opts(cfg.channels_file)
    with cli_stopping():
        try:
            for path, job in list_jobs(cfg):
                check_stop()
                if not opts.get(job.get("login"), True):
                    continue  # uploads disabled for this channel
                # Never write `job` back here: it was read without the lock, and the watcher may have finished it since
                process_job(cfg, path, progress, retry=args.retry)
                print()
            check_stop()
            maybe_derive(cfg, force=True)  # derive immediately for items with nothing still recording
            check_stop()
            maybe_verify(cfg, check_now=True)
        except Stopped:
            print("\nStopped")
            return
    if n := sum(job.get("status") == "attention" for _, job in list_jobs(cfg)):
        print(f"{n} file(s) need attention and were not uploaded (see `twrec status`)")


def main() -> None:
    p = argparse.ArgumentParser(prog="twrec", description="Record Twitch live streams and upload them to the Internet Archive")
    p.add_argument("-c", "--config", default="config.toml", help="config file path (default: ./config.toml)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create config.toml and channels.txt").set_defaults(fn=cmd_init)
    r = sub.add_parser("run", help="watch and record (foreground; stop with q, Ctrl+C or `twrec stop`)")
    r.add_argument("--no-upload", action="store_true", help="record only, do not upload")
    r.add_argument("--web", metavar="[HOST:]PORT", help="also serve the status page, e.g. 8787 (binds 127.0.0.1 by default)")
    r.set_defaults(fn=lambda a: Watcher(Config(Path(a.config)), not a.no_upload).run(a.web))
    sub.add_parser("status", help="show watcher/recording/upload status").set_defaults(fn=cmd_status)
    st = sub.add_parser("stop", help="stop the running `twrec run` cleanly (like Ctrl+C or q in its terminal)")
    how = st.add_mutually_exclusive_group()
    how.add_argument("--now", action="store_true", help="do not wait for streamlink to clean up (like pressing Ctrl+C twice)")
    how.add_argument("--leftovers", action="store_true",
                     help="stop streamlink/ffmpeg processes left behind by an earlier twrec run (e.g. after kill -9)")
    st.set_defaults(fn=cmd_stop)
    a = sub.add_parser("add", help="add channels")
    a.add_argument("channels", nargs="+")
    a.add_argument("--no-upload", action="store_true", help="record these channels without uploading")
    a.set_defaults(fn=cmd_add)
    s = sub.add_parser("set-upload", help="turn uploads on/off per channel: set-upload on|off CHANNEL...")
    s.add_argument("state", choices=["on", "off"])
    s.add_argument("channels", nargs="+")
    s.set_defaults(fn=cmd_set_upload)
    d = sub.add_parser("rm", help="remove channels")
    d.add_argument("channels", nargs="+")
    d.set_defaults(fn=cmd_rm)
    sub.add_parser("ls", help="list channels").set_defaults(fn=cmd_ls)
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
    how.add_argument("--upload-ts", action="store_true", help="upload the .ts itself")
    v.set_defaults(fn=cmd_resolve)
    c = sub.add_parser("check", help="check who is live now (no recording)")
    c.add_argument("channels", nargs="*")
    c.set_defaults(fn=cmd_check)
    u = sub.add_parser("upload", help="process the upload queue only (no watching)")
    u.add_argument("--retry", action="store_true", help="retry failed jobs immediately too")
    u.set_defaults(fn=cmd_upload)
    w = sub.add_parser("web", help="serve the status page (read-only; can run separately from run)")
    w.add_argument("listen", nargs="?", default="8787", metavar="[HOST:]PORT",
                   help="default: 127.0.0.1:8787")
    w.set_defaults(fn=lambda a: serve_web(Config(Path(a.config)), *parse_listen(a.listen)))
    args = p.parse_args()

    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if args.cmd == "run":
        handlers.append(logging.FileHandler(Path(args.config).resolve().parent / "twrec.log",
                                            encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S", handlers=handlers)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    args.fn(args)
