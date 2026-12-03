"""config.toml and channels.txt."""

from __future__ import annotations

import os
import re
import sys
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .util import write_text_atomic


# ───────────────────────── Config ─────────────────────────

DEFAULT_CONFIG = """\
# twrec config (relative paths are resolved against this file's directory)

check_interval = 30          # how often to check who is live (seconds)
timezone = ""                # IANA time zone for {date} and file names, e.g. "Asia/Taipei"; empty = system local time
output_dir = "recordings"    # where recordings are stored
channels_file = "channels.txt"
quality = "best"             # streamlink quality, e.g. "best" / "1080p60,best"
segment = ""                 # segment length, e.g. "2h", "90m"; empty = no segmenting
segment_overlap = 15         # seconds consecutive segments overlap (next one starts early so nothing is lost)
reconnect_window = "30m"     # a recording starting within this long after the channel's previous one ended joins the
                             # same item and keeps its {date} (disconnects / restarts past midnight); 0 = off
remux_mp4 = true             # losslessly remux finished recordings to mp4 with ffmpeg, uploaded or not (requires ffmpeg and ffprobe; if it fails, the .ts is kept and not uploaded, see `twrec resolve`)
streamlink_args = []         # extra streamlink arguments
delete_after_upload = true   # delete local files once every upload target has them (verified) and keep_hours has passed
keep_hours = 72              # hours to keep local files after their last upload before deleting (0 = as soon as verified)

[twitch]
auth_token = ""              # optional: auth-token cookie from your browser (sub/Turbo accounts skip ads)

[ia]
enabled = true
# Get keys at https://archive.org/account/s3.php
# or set the IA_ACCESS_KEY / IA_SECRET_KEY environment variables instead
access_key = ""
secret_key = ""
# Naming templates. Variables: {login} channel login, {name} display name,
#   {date} stream start date (local time), {stream_id}, {title} stream title at start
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
description = "Twitch stream by {name} on {date}\\n{title}"
tags = ["{login}", "Twitch", "VOD"]
category_id = "20"           # 20 = Gaming, 22 = People & Blogs, 24 = Entertainment
privacy = "private"          # private / unlisted / public
made_for_kids = false
notify_subscribers = false
"""
DURATION_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


def parse_duration(s) -> int:
    """'2h' / '90m' / '1h30m' / '45s' or a bare number (seconds) -> seconds; empty -> 0 (no segmenting)."""
    if not s:
        return 0
    if isinstance(s, (int, float)) or str(s).isdigit():
        return int(s)
    m = DURATION_RE.match(str(s).strip().lower())
    if not m or not any(m.groups()):
        sys.exit(f"Cannot parse segment length: {s!r} (e.g. 2h, 90m, 1h30m)")
    h, mi, se = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + se


def name_vars(job: dict) -> dict:
    return {"login": job["login"], "name": job.get("name") or job["login"],
            "date": job["date"], "stream_id": job.get("stream_id", ""),
            "title": job.get("stream_title", "")}


def part_vars(job: dict) -> dict:
    """name_vars plus the part number, for templates expanded after a recording is finalized."""
    part = job.get("part", 1)
    parted = job.get("parted", Path(job.get("file", "")).stem.endswith(f"-p{part}"))
    return {**name_vars(job), "part": part, "part_suffix": f" p{part}" if parted else ""}


# ───────────────────────── Upload targets ─────────────────────────

TARGETS = ("ia", "youtube")  # in the order they are uploaded to
TARGET_LABELS = {"ia": "IA", "youtube": "YouTube"}
YT_PRIVACY = ("private", "unlisted", "public")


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
        self.auth_token = tw.get("auth_token", "") or None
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
        self.yt_description = yt.get("description", "Twitch stream by {name} on {date}\n{title}")
        self.yt_tags = list(yt.get("tags", ["{login}", "Twitch", "VOD"]))
        self.yt_category = str(yt.get("category_id", "20"))
        self.yt_privacy = str(yt.get("privacy", "private")).lower()
        if self.yt_privacy not in YT_PRIVACY:
            sys.exit(f"Invalid [youtube] privacy in {self.path}: {self.yt_privacy!r} (one of {', '.join(YT_PRIVACY)})")
        self.yt_made_for_kids = bool(yt.get("made_for_kids", False))
        self.yt_notify = bool(yt.get("notify_subscribers", False))
        # Upload targets in use, in upload order. One that is not set up yet (no keys, not authorized)
        # still counts: files wait for it instead of being deleted without it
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

    def channel_targets(self, login: str, opts: dict | None = None) -> list[str]:
        """The upload targets in use for a channel: those enabled in the config, minus the ones its
        channels.txt line turns off. Unlisted channels get all of them."""
        if opts is None:
            opts = read_channel_opts(self.channels_file)
        off = opts.get(login, frozenset())
        return [] if ALL in off else [t for t in self.targets if t not in off]

    def upload_on(self, login: str) -> bool:
        """Whether a channel is uploaded anywhere (unlisted channels count as on)."""
        return bool(self.channel_targets(login))


# ───────────────────────── Channels ─────────────────────────

LOGIN_RE = re.compile(r"(?:twitch\.tv/)?([A-Za-z0-9_]{1,25})/?$")


def parse_login(s: str) -> str | None:
    m = LOGIN_RE.search(s.strip())
    return m.group(1).lower() if m else None


# Per-line options in channels.txt: `<channel> no-upload` = record only, never upload;
# `<channel> no-youtube` (or no-ia) = do not upload this channel to that target
NO_UPLOAD = "no-upload"
ALL = "*"  # in a channel's set of targets that are off: all of them


def off_token(target: str | None) -> str:
    return NO_UPLOAD if target is None else f"no-{target}"


def parse_channel_line(line: str) -> tuple[str, frozenset[str]] | None:
    """'login [no-upload | no-<target>...]  # comment' -> (login, targets turned off, ALL for no-upload);
    None for blank/invalid lines."""
    tok = line.split("#", 1)[0].split()
    if not tok or not (login := parse_login(tok[0])):
        return None
    off = set()
    for t in (t.lower() for t in tok[1:]):
        if t == NO_UPLOAD:
            off.add(ALL)
        elif t.startswith("no-") and t[3:] in TARGETS:
            off.add(t[3:])
    return login, frozenset(off)


def read_channel_opts(path: Path) -> dict[str, frozenset[str]]:
    """{login: upload targets turned off}, in file order."""
    out: dict[str, frozenset[str]] = {}
    if path.exists():
        for line in path.read_text("utf-8").splitlines():
            if (c := parse_channel_line(line)) and c[0] not in out:
                out[c[0]] = c[1]
    return out


def read_channels(path: Path) -> list[str]:
    return list(read_channel_opts(path))


def set_channel_upload(path: Path, logins: set[str], on: bool, target: str | None = None) -> list[str]:
    """Turn uploads on or off for these channels in channels.txt: to every target, or only to `target`.
    Preserves comments and other lines. Returns the channels whose setting actually changed."""
    if not path.exists():
        return []
    lines, changed = [], []
    for line in path.read_text("utf-8").splitlines():
        c = parse_channel_line(line)
        if c and c[0] in logins:
            off = set(c[1])
            if target is None:
                off = {ALL} if not on else set()
            elif on and ALL in off:  # turning one target on for a channel with uploads off: only that one
                off = {t for t in TARGETS if t != target}
            elif on:
                off.discard(target)
            elif ALL not in off:
                off.add(target)
            if set(TARGETS) <= off:
                off = {ALL}
            body, sep, comment = line.partition("#")
            words = body.split()
            # Keep the user's own words; only the upload options are rewritten, in a fixed order
            tok = [words[0]] + [t for t in words[1:] if parse_channel_line(f"x {t}")[1] == frozenset()
                                and t.lower() != NO_UPLOAD]
            tok += [off_token(None)] if ALL in off else [off_token(t) for t in TARGETS if t in off]
            if frozenset(off) != c[1]:
                changed.append(c[0])
                line = " ".join(tok) + (f"  {sep}{comment}" if sep else "")
        lines.append(line)
    write_text_atomic(path, "\n".join(lines) + "\n")
    return changed
