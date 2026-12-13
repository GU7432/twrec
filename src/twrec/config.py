"""config.toml and channels.txt."""

from __future__ import annotations

import os
import re
import shlex
import sys
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import douyin
from .util import try_lock, unlock, write_text_atomic


# ───────────────────────── Config ─────────────────────────

DEFAULT_CONFIG = """\
# twrec config (relative paths are resolved against this file's directory)

check_interval = 30          # how often to check who is live (seconds)
timezone = ""                # IANA time zone for {date} and file names, e.g. "Asia/Taipei"; empty = system local time
output_dir = "recordings"    # where recordings are stored
channels_file = "channels.txt"
quality = "best"             # streamlink quality for Twitch, e.g. "best" / "1080p60,best" (Douyin: see [douyin])
segment = ""                 # segment length, e.g. "2h", "90m"; empty = no segmenting
segment_overlap = 15         # seconds consecutive segments overlap (next one starts early so nothing is lost; Twitch
                             # only: Douyin is cut at keyframes, without overlaps or gaps)
reconnect_window = "30m"     # a recording starting within this long after the channel's previous one ended joins the
                             # same item and keeps its {date} (disconnects / restarts past midnight); 0 = off
remux_mp4 = true             # losslessly remux finished recordings to mp4 with ffmpeg, uploaded or not (requires ffmpeg and ffprobe; if it fails, the .ts is kept and not uploaded, see `twrec resolve`)
streamlink_args = []         # extra streamlink arguments
stop_timeout = 30            # on Ctrl+C / q / `twrec stop`: how long streamlink may take to finish cleanly (seconds)
# Uploads have three switches, each on its own: `upload` (master switch) and one per target, [ia] enabled and
# [youtube] enabled. The same three exist per channel in channels.txt (no-upload, no-ia, no-youtube) and per run
# (run --no-upload / --no-ia / --no-youtube). A file goes to a target only if all switches for it are on
upload = true                # master switch: false = record only, keep every file locally until it is turned on
delete_after_upload = true   # delete local files once every upload target has them (verified) and keep_hours has passed
keep_hours = 72              # hours to keep local files after their last upload before deleting (0 = as soon as verified)

[twitch]
auth_token = ""              # optional: auth-token cookie from your browser (sub/Turbo accounts skip ads)

[douyin]
# Douyin (抖音) rooms are listed in channels.txt as douyin:<room number> (a room URL works too)
check_interval = 60          # how often to check each Douyin room (seconds; each room is one page request)
quality = "best"             # "best" = the highest resolution, then bitrate; or Douyin's names in order of
                             # preference, e.g. "origin,uhd,hd" (names: origin uhd hd sd ld md)
min_height = 0               # e.g. 1080: if the best stream is lower, read the room page again (up to 3 times,
                             # as each lists different streams) before recording what there is; 0 = no minimum

[ia]
enabled = true
# Get keys at https://archive.org/account/s3.php
# or set the IA_ACCESS_KEY / IA_SECRET_KEY environment variables instead
access_key = ""
secret_key = ""
# Naming templates. Variables: {login} channel login (douyin-<room number> for Douyin), {name} display name,
#   {date} stream start date (local time), {stream_id}, {title} stream title at start,
#   {platform} Twitch or Douyin
identifier = "{login}-{date}"            # same streamer + same day go into one item
filename = "{login}-{date}"              # -p1, -p2, ... appended when there are several files
title = "{login} VOD - {date}"
subject = ["VOD", "livestream", "{login}"]
mediatype = "movies"
collection = ""              # empty = unspecified, IA decides (like `ia upload` without a collection)
queue_derive = true          # let IA generate derivatives/previews; queued once per item after all files upload
derive_delay = 3600          # seconds to wait after the last upload before deriving (lets reconnect recordings join)

[ia.extra_metadata]          # extra item metadata (optional; templates work here too)
# description = "Twitch stream recording of {name}"

[youtube]
enabled = false
# An OAuth client of type "Desktop app" from https://console.cloud.google.com/apis/credentials
# (with the YouTube Data API v3 enabled), then run `twrec auth youtube` once
client_id = ""
client_secret = ""
token_file = "youtube_token.json"        # written by `twrec auth youtube`; keep it private
# Templates: the [ia] variables, plus {part} (part number) and {part_suffix} (" p2" etc.,
# empty for a file without a part number). Titles are cut to 100 characters; < and > are removed
title = "{name} {date}{part_suffix} | {title}"
description = "{platform} stream by {name} on {date}\\n{title}"
tags = ["{login}", "{platform}", "VOD"]
category_id = "20"           # 20 = Gaming, 22 = People & Blogs, 24 = Entertainment
privacy = "private"          # private / unlisted / public
made_for_kids = false
notify_subscribers = false
# YouTube takes videos of up to 12 hours (and 256 GB). The length of each file is checked with ffprobe first
max_duration = "11h55m"      # the longest file uploaded as one video (at most 12h; a little less allows for
                             # timestamp differences); "" or 0 = do not check the length
too_long = "split"           # a longer file: "split" = upload it as several videos, " (1/2)" etc. added to the
                             # title, together exactly the original (copied, not re-encoded; streamed by ffmpeg,
                             # nothing written to disk); "block" = do not upload it, and show why until you deal with it

[web]
control = false              # true = allow making changes from the status page (requires login; token in web_token)
public_view = true           # false = require login to view the status page too (when control = true)

[hooks]
# A command run once an item is complete: none of its files is still recording or waiting to be remuxed, and
# reconnect_window has passed since its channel last recorded. It gets the path of the item's manifest
# (manifests/<identifier>.json: its files in order, with when each one's first data arrived) as its last
# argument, and runs in the upload worker, so uploads wait for it. If it fails it is tried twice more
item_done = ""                # e.g. "python3 /home/me/audio_hook.py"; empty = none
"""
DURATION_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


def parse_duration(s, what: str = "segment length") -> int:
    """'2h' / '90m' / '1h30m' / '45s' or a bare number (seconds) -> seconds; empty -> 0 (no segmenting)."""
    if isinstance(s, bool):
        sys.exit(f"Cannot parse {what}: {s!r} (e.g. 2h, 90m, 1h30m)")
    if not s:
        return 0
    if isinstance(s, (int, float)) or str(s).isdigit():
        try:
            n = int(s)
        except (ValueError, OverflowError):
            n = -1
        if (isinstance(s, (int, float)) and s < 0) or n < 0:
            sys.exit(f"Cannot parse {what}: {s!r} (e.g. 2h, 90m, 1h30m)")
        return n
    m = DURATION_RE.match(str(s).strip().lower())
    if not m or not any(m.groups()):
        sys.exit(f"Cannot parse {what}: {s!r} (e.g. 2h, 90m, 1h30m)")
    h, mi, se = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + se


def platform_label(login: str) -> str:
    return "Douyin" if douyin.is_douyin(login) else "Twitch"


def name_vars(job: dict) -> dict:
    return {"login": job["login"], "name": job.get("name") or job["login"],
            "date": job["date"], "stream_id": job.get("stream_id", ""),
            "title": job.get("stream_title", ""), "platform": platform_label(job["login"])}


def part_vars(job: dict) -> dict:
    """name_vars plus the part number, for templates expanded after a recording is finalized."""
    part = job.get("part", 1)
    parted = job.get("parted", Path(job.get("file", "")).stem.endswith(f"-p{part}"))
    return {**name_vars(job), "part": part, "part_suffix": f" p{part}" if parted else ""}


# ───────────────────────── Upload targets ─────────────────────────

TARGETS = ("ia", "youtube")  # in the order they are uploaded to
TARGET_LABELS = {"ia": "IA", "youtube": "YouTube"}
YT_PRIVACY = ("private", "unlisted", "public")
YT_TOO_LONG = ("split", "block")
YT_MAX_SECONDS = 12 * 3600  # the longest video YouTube takes


class Config:
    def __init__(self, path: Path):
        self.path = path.resolve()
        self.base = self.path.parent
        if not self.path.exists():
            sys.exit(f"Config file {self.path} not found; run `twrec init` first")
        d = tomllib.loads(self.path.read_text("utf-8"))
        tw, ia = d.get("twitch", {}), d.get("ia", {})
        self.check_interval = max(10, int(d.get("check_interval", 30)))
        self.output_dir = self.base / d.get("output_dir", "recordings")
        self.channels_file = self.base / d.get("channels_file", "channels.txt")
        self.quality = d.get("quality", "best")
        self.segment = parse_duration(d.get("segment", ""))
        self.overlap = max(0, int(d.get("segment_overlap", 15)))
        self.reconnect_window = parse_duration(d.get("reconnect_window", "30m"))
        tz = str(d.get("timezone", "") or "").strip()
        try:
            self.tz = ZoneInfo(tz) if tz else None  # None = system local time
        except (ZoneInfoNotFoundError, ValueError):
            sys.exit(f"Unknown timezone: {tz!r} (use an IANA name such as Asia/Taipei)")
        self.remux_mp4 = bool(d.get("remux_mp4", True))
        self.streamlink_args = list(d.get("streamlink_args", []))
        self.stop_timeout = max(0, int(d.get("stop_timeout", 30)))
        self.auth_token = tw.get("auth_token", "") or None
        dy = d.get("douyin", {})
        self.douyin_interval = max(10, int(dy.get("check_interval", 60)))
        self.douyin_quality = [q.strip().lower() for q in str(dy.get("quality", "best")).split(",") if q.strip()]
        if not self.douyin_quality:
            self.douyin_quality = ["best"]
        self.douyin_min_height = max(0, int(dy.get("min_height", 0)))
        self.upload = bool(d.get("upload", True))  # master switch
        self.ia_enabled = bool(ia.get("enabled", True))
        self.ia_access = ia.get("access_key") or os.environ.get("IA_ACCESS_KEY", "")
        self.ia_secret = ia.get("secret_key") or os.environ.get("IA_SECRET_KEY", "")
        self.ia_identifier = ia.get("identifier", "{login}-{date}")
        self.ia_filename = ia.get("filename", "{login}-{date}")
        self.ia_title = ia.get("title", "{login} VOD - {date}")
        self.ia_subject = list(ia.get("subject", ["VOD", "livestream", "{login}"]))
        self.ia_mediatype = ia.get("mediatype", "movies")
        self.ia_collection = ia.get("collection", "")
        self.ia_derive = bool(ia.get("queue_derive", True))
        self.ia_derive_delay = max(0, int(ia.get("derive_delay", 3600)))
        self.derive_file = self.base / "derive.json"
        # Top level since there are several targets; [ia] is where older configs have them
        self.delete_after_upload = bool(d.get("delete_after_upload", ia.get("delete_after_upload", True)))
        self.keep_hours = max(0.0, float(d.get("keep_hours", ia.get("keep_hours", 72))))
        self.verify_file = self.base / "verify.json"
        self.ia_extra = dict(ia.get("extra_metadata", {}))
        self.state_file = self.base / "state.json"
        self.lock_file = self.base / ".twrec.lock"
        self.parts_file = self.base / "parts.json"
        self.items_file = self.base / "items.json"
        self.history_file = self.base / "history.jsonl"
        yt = d.get("youtube", {})
        self.yt_enabled = bool(yt.get("enabled", False))
        self.yt_client_id = yt.get("client_id") or os.environ.get("YT_CLIENT_ID", "")
        self.yt_client_secret = yt.get("client_secret") or os.environ.get("YT_CLIENT_SECRET", "")
        self.yt_token_file = self.base / yt.get("token_file", "youtube_token.json")
        self.yt_title = yt.get("title", "{name} {date}{part_suffix} | {title}")
        self.yt_description = yt.get("description", "{platform} stream by {name} on {date}\n{title}")
        self.yt_tags = list(yt.get("tags", ["{login}", "{platform}", "VOD"]))
        self.yt_category = str(yt.get("category_id", "20"))
        self.yt_privacy = str(yt.get("privacy", "private")).lower()
        if self.yt_privacy not in YT_PRIVACY:
            sys.exit(f"Invalid [youtube] privacy in {self.path}: {self.yt_privacy!r} (one of {', '.join(YT_PRIVACY)})")
        self.yt_made_for_kids = bool(yt.get("made_for_kids", False))
        self.yt_notify = bool(yt.get("notify_subscribers", False))
        self.yt_max_duration = parse_duration(yt.get("max_duration", "11h55m"), "[youtube] max_duration")
        if self.yt_max_duration > YT_MAX_SECONDS:
            sys.exit(f"Invalid [youtube] max_duration in {self.path}: YouTube takes videos of up to 12h")
        self.yt_too_long = str(yt.get("too_long", "split")).lower()
        if self.yt_too_long not in YT_TOO_LONG:
            sys.exit(f"Invalid [youtube] too_long in {self.path}: {self.yt_too_long!r} (one of {', '.join(YT_TOO_LONG)})")
        web = d.get("web", {})
        self.web_control = bool(web.get("control", False))
        self.web_public_view = bool(web.get("public_view", True))
        self.web_token_file = self.base / "web_token"
        self.actions_file = self.base / "actions.jsonl"
        hk = d.get("hooks", {})
        try:
            self.item_done_hook = shlex.split(str(hk.get("item_done", "") or ""))
        except ValueError as e:
            sys.exit(f"Invalid [hooks] item_done in {self.path}: {e}")
        self.hooks_file = self.base / "hooks.json"
        self.manifests_dir = self.base / "manifests"
        # Upload targets switched on, in upload order (whatever the master switch says). One that is not set
        # up yet (no keys, not authorized) still counts: files wait for it instead of being deleted without it
        self.targets = [t for t, on in (("ia", self.ia_enabled), ("youtube", self.yt_enabled)) if on]
        self._check_templates()

    def _check_templates(self) -> None:
        """Reject bad templates up front; otherwise they only fail once something is being recorded."""
        templates = [("identifier", self.ia_identifier), ("filename", self.ia_filename), ("title", self.ia_title)]
        templates += [("subject", x) for x in self.ia_subject]
        for k, val in self.ia_extra.items():
            templates += [(f"extra_metadata.{k}", x) for x in (val if isinstance(val, list) else [val])]
        # IA templates are expanded before the part number is known; YouTube ones only at upload time
        yt = [("title", self.yt_title), ("description", self.yt_description)]
        yt += [("tags", x) for x in self.yt_tags]
        # Optional values stay empty, as they can be in a real job
        job = {"login": "login", "date": "2026-01-01"}
        for section, items, sample in (("ia", templates, name_vars(job)), ("youtube", yt, part_vars(job))):
            for key, template in items:
                try:
                    str(template).format(**sample)
                except (LookupError, ValueError, AttributeError, TypeError) as e:
                    sys.exit(f"Invalid template in {self.path}: [{section}] {key} = {template!r} "
                             f"({type(e).__name__}: {e}); "
                             f"available variables: {', '.join(f'{{{v}}}' for v in sample)}; "
                             "write {{ and }} for literal braces")

    def channels(self) -> list[str]:
        return read_channels(self.channels_file)

    def channel_switches(self, login: str, opts: dict | None = None) -> dict[str, bool]:
        """The channel's own switches from channels.txt: {"upload": master, target: on}, for every switch.
        Unlisted channels have all of them on."""
        if opts is None:
            opts = read_channel_opts(self.channels_file)
        off = opts.get(login, frozenset())
        return {name: name not in off for name in SWITCHES}

    def channel_targets(self, login: str, opts: dict | None = None) -> list[str]:
        """The upload targets a channel's files go to: every target whose switches are all on, in the
        config (master switch and the target's `enabled`) and in channels.txt (no-upload and no-<target>)."""
        sw = self.channel_switches(login, opts)
        if not (self.upload and sw[MASTER]):
            return []
        return [t for t in self.targets if sw[t]]

    def upload_on(self, login: str) -> bool:
        """Whether a channel is uploaded anywhere (unlisted channels count as on)."""
        return bool(self.channel_targets(login))


# ───────────────────────── Channels ─────────────────────────

LOGIN_RE = re.compile(r"(?:twitch\.tv/)?([A-Za-z0-9_]{1,25})/?$")
TWITCH_LOGIN_RE = re.compile(r"[A-Za-z0-9_]{1,25}")
# <platform>:<id>, the way channels.txt lists channels (a URL's scheme, https://, is not a platform)
PLATFORM_RE = re.compile(r"^([A-Za-z][A-Za-z0-9]*):(?!//)(.*)$")
TWITCH = "twitch"


def parse_login(s: str) -> str | None:
    """A channel as written in channels.txt or given on the command line -> its key: the Twitch login
    (lowercase), or douyin-<room number> for a Douyin room.

    Written as <platform>:<id> (twitch:foo, douyin:123, what channels.txt holds), or as a URL. A bare
    login is a Twitch one, as channels.txt had it before there were several platforms."""
    s = s.strip()
    if dy := douyin.parse_channel(s):
        return dy
    if "douyin.com" in s.lower():
        return None  # a Douyin URL that is not a room's: not a Twitch login either
    if m := PLATFORM_RE.match(s):
        if m.group(1).lower() != TWITCH:
            return None  # a platform twrec does not know: not a Twitch login either
        return m.group(2).lower() if TWITCH_LOGIN_RE.fullmatch(m.group(2)) else None
    m = LOGIN_RE.search(s)
    return m.group(1).lower() if m else None


def channel_spec(login: str) -> str:
    """A channel's key -> how channels.txt writes it: <platform>:<id>, e.g. twitch:foo or douyin:123."""
    if douyin.is_douyin(login):
        return f"douyin:{douyin.rid(login)}"
    return f"{TWITCH}:{login}"


# Per-line switches in channels.txt, each on its own: `<channel> no-upload` = master switch off (record
# only, keep the files); `<channel> no-ia` / `no-youtube` = do not upload this channel to that target.
# Turning the master switch back on does not change the target switches, and the other way round
MASTER = "upload"
SWITCHES = (MASTER, *TARGETS)
ALL = MASTER  # older name
NO_UPLOAD = "no-upload"


def off_token(switch: str | None) -> str:
    return f"no-{switch or MASTER}"


def parse_channel_line(line: str) -> tuple[str, frozenset[str]] | None:
    """'login [no-upload] [no-<target>...]  # comment' -> (login, the switches that are off);
    None for blank/invalid lines."""
    tok = line.split("#", 1)[0].split()
    if not tok or not (login := parse_login(tok[0])):
        return None
    off = {t[3:] for t in (t.lower() for t in tok[1:]) if t.startswith("no-") and t[3:] in SWITCHES}
    return login, frozenset(off)


def read_channel_opts(path: Path) -> dict[str, frozenset[str]]:
    """{login: the switches that are off}, in file order."""
    return dict(_opts_of(path.read_text("utf-8"))) if path.exists() else {}


def read_channels(path: Path) -> list[str]:
    return list(read_channel_opts(path))


def _channels_lock(path: Path):
    return try_lock(path.with_name(".channels.lock"), block=True)


def channel_line(login: str, off: set[str] | frozenset[str], line: str = "") -> str:
    """The channels.txt line for a channel with these switches off, in the one format written:
    '<platform>:<id> [other words] [no-<switch>...]  # comment'. Given the line it replaces, the user's
    other words and the comment are kept; the channel and the switches are rewritten, in a fixed order."""
    body, sep, comment = line.partition("#")
    words = body.split()
    tok = [channel_spec(login)] + [w for w in words[1:] if not parse_channel_line(f"x {w}")[1]]
    tok += [off_token(n) for n in SWITCHES if n in off]
    return " ".join(tok) + (f"  {sep}{comment}" if sep else "")


def add_channels(path: Path, channels: list[str],
                 off: set[str] | frozenset[str] = frozenset()) -> tuple[list[str], list[str], list[str]]:
    """Add channels to channels.txt with the given switches off.
    Returns (added, already_listed, invalid)."""
    lock = _channels_lock(path)
    try:
        current = set(read_channels(path))
        added, already, invalid = [], [], []
        for c in channels:
            login = parse_login(c)
            if not login:
                invalid.append(c)
            elif login in current or login in added:
                already.append(login)
            else:
                added.append(login)
        if added:
            text = path.read_text("utf-8") if path.exists() else ""
            if text and not text.endswith("\n"):
                text += "\n"
            write_text_atomic(path, text + "".join(f"{channel_line(l, off)}\n" for l in added))
        return added, already, invalid
    finally:
        unlock(lock)


def remove_channels(path: Path, channels: list[str]) -> list[str]:
    """Remove channels from channels.txt. Preserves comments and other lines. Returns removed logins."""
    targets = {l for c in channels if (l := parse_login(c))}
    if not path.exists() or not targets:
        return []
    lock = _channels_lock(path)
    try:
        if not path.exists():
            return []
        kept, removed = [], []
        for line in path.read_text("utf-8").splitlines():
            c = parse_channel_line(line)
            login = c[0] if c else None
            if login in targets:
                removed.append(login)
            else:
                kept.append(line)
        if removed:
            write_text_atomic(path, ("\n".join(kept) + "\n") if kept else "")
        return removed
    finally:
        unlock(lock)


def set_channel_upload(path: Path, logins: set[str], on: bool, switch: str | None = None) -> list[str]:
    """Turn one switch (the master switch by default, or a target's) on or off for these channels in
    channels.txt. The other switches stay as they are. Preserves comments and other words on the line.
    Returns the channels whose switch actually changed."""
    switch = switch or MASTER
    if not path.exists():
        return []
    lock = _channels_lock(path)
    try:
        if not path.exists():
            return []
        lines, changed = [], []
        for line in path.read_text("utf-8").splitlines():
            c = parse_channel_line(line)
            if c and c[0] in logins and (switch in c[1]) == on:
                off = set(c[1]) - {switch} if on else set(c[1]) | {switch}
                line = channel_line(c[0], off, line)
                changed.append(c[0])
            lines.append(line)
        write_text_atomic(path, "\n".join(lines) + "\n")
        return changed
    finally:
        unlock(lock)


def format_channels(path: Path, write: bool = False) -> list[tuple[int, str, str]]:
    """Rewrite every channel line of channels.txt in the one format (see channel_line): twitch:foo for a
    bare login or a Twitch URL, douyin:123 for a Douyin URL, switches lowercase in a fixed order.
    Comments, blank lines and lines that are not channels are kept as they are.
    Returns the lines that change, as (line number, before, after); with write, also writes them,
    after copying the file to channels.txt.bak. The channels and their switches stay the same."""
    if not path.exists():
        return []
    lock = _channels_lock(path)
    try:
        if not path.exists():
            return []
        text = path.read_text("utf-8")
        lines, changes = [], []
        for n, line in enumerate(text.splitlines(), 1):
            if c := parse_channel_line(line):
                new = channel_line(c[0], c[1], line.strip())
                if new != line:
                    changes.append((n, line, new))
                    line = new
            lines.append(line)
        if write and changes:
            new_text = "\n".join(lines) + "\n"
            if _opts_of(new_text) != _opts_of(text):  # should not happen; never risk the channel list on it
                raise RuntimeError(f"Formatting {path} would change its channels; nothing written")
            write_text_atomic(path.with_name(path.name + ".bak"), text)
            write_text_atomic(path, new_text)
        return changes
    finally:
        unlock(lock)


def _opts_of(text: str) -> list[tuple[str, frozenset[str]]]:
    """The channels of a channels.txt text and their switches, in order, as read_channel_opts sees them."""
    out: dict[str, frozenset[str]] = {}
    for line in text.splitlines():
        if (c := parse_channel_line(line)) and c[0] not in out:
            out[c[0]] = c[1]
    return list(out.items())
