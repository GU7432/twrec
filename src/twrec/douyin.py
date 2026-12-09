"""Douyin (抖音) live rooms: live checks and picking the stream to record.

A room is read from its page, https://live.douyin.com/<web_rid>, as streamlink's Douyin plugin does: the
page embeds the room's state (self.__pace_f.push(...) chunks of a React Server Components payload), with
no signed API call needed. The page also holds every quality with its real resolution and bitrate (in a
chunk of its own that live_core_sdk_data refers to), which streamlink does not use: twrec picks the stream
from those and hands its URL to streamlink. Which qualities a page lists varies from one request to the
next, so a recording looks at a few pages before picking.

After a stream ends, Douyin may still report status 2 with a replay stream (biliup ran into this): a room
with a finish_time, or a stream URL marked rtm_expr_tag=reflow_room_info, counts as offline.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid

import requests

from .util import check_stop, pause

log = logging.getLogger("twrec")

PREFIX = "douyin-"  # channel key: douyin-<web_rid>. Twitch logins cannot contain "-", so there is no clash
RID_RE = r"[A-Za-z0-9_]{1,64}"
# douyin:<rid>, douyin-<rid>, live.douyin.com/<rid>, www.douyin.com/live/<rid>, douyin.com/<rid>
CHANNEL_RE = re.compile(rf"^(?:douyin[:-]|(?:https?://)?(?:live\.|www\.)?douyin\.com/(?:live/)?\+?)({RID_RE})/?(?:[?#].*)?$",
                        re.IGNORECASE)
LIVE_URL = "https://live.douyin.com/"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": USER_AGENT, "Referer": LIVE_URL}
STATUS_LIVE = 2
REPLAY_TAG = "rtm_expr_tag=reflow_room_info"
REQUEST_GAP = 1.5  # seconds between two page requests, to stay clear of rate limits
PICK_PAGES = 3     # this many pages are read to pick the stream of a recording (fewer once min_height is met)
# flv_pull_url names, best first: used only when the page has no resolution for its streams
LEGACY_ORDER = ("full_hd1", "hd1", "sd2", "sd1")

PUSH_RE = re.compile(r'self\.__pace_f\.push\(\[\d+,("(?:[^"\\]|\\.)*")\]\)')


def parse_channel(s: str) -> str | None:
    """'douyin:123', 'douyin-123' or a Douyin live URL -> 'douyin-123'; None if s is none of them."""
    m = CHANNEL_RE.match(s.strip())
    return PREFIX + m.group(1) if m else None


def is_douyin(login: str) -> bool:
    return login.startswith(PREFIX)


def rid(login: str) -> str:
    return login[len(PREFIX):]


def room_url(login: str) -> str:
    return LIVE_URL + rid(login)


# ───────────────────────── Reading a room page ─────────────────────────


class PageError(ValueError):
    """The page did not have what a room page has (changed layout, a captcha, ...)."""


def _chunks(html: str) -> list[str]:
    out = []
    for raw in PUSH_RE.findall(html):
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


def _room_state(chunks: list[str]) -> dict:
    """roomStore.roomInfo from the chunk with the page's state."""
    for c in reversed(chunks):
        if "roomStore" not in c or "state" not in c:
            continue
        try:
            rows = json.loads(re.sub(r"^\w+:", "", c, count=1))
        except ValueError:
            continue
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and isinstance(row.get("state"), dict):
                info = (row["state"].get("roomStore") or {}).get("roomInfo")
                if isinstance(info, dict):
                    return info
    raise PageError("no room data in the page")


def _resolve(ref: str, text: str):
    """A "$<id>" reference of the payload: the row "<id>:T<hex length>,<text>" or "<id>:<json>"."""
    m = re.match(r"^\$([0-9a-f]+)$", ref)
    if not m:
        return None
    row = re.search(rf"(?m)^{m.group(1)}:(?:T[0-9a-f]+,)?\s*", text)
    if not row:
        return None
    try:
        return json.JSONDecoder().raw_decode(text, row.end())[0]
    except ValueError:
        return None


def _height(res: str) -> int:
    m = re.match(r"^(\d+)x(\d+)$", str(res or ""))
    return min(int(m[1]), int(m[2])) if m else 0  # portrait streams are 1080x1920: count the short side


def _candidates(stream_url: dict, text: str) -> list[dict]:
    """Every video stream of the room: [{name, url, height, bitrate, codec}], best first."""
    out: list[dict] = []
    data = ((stream_url.get("live_core_sdk_data") or {}).get("pull_data") or {}).get("stream_data")
    if isinstance(data, str):
        data = _resolve(data, text) if data.startswith("$") else _loads(data)
    qualities = (data or {}).get("data") if isinstance(data, dict) else None
    if isinstance(qualities, dict):
        for name, q in qualities.items():
            main = (q or {}).get("main") or {}
            url = main.get("flv")
            if not url or "only_audio=1" in url:
                continue
            sdk = _loads(main.get("sdk_params")) or {}
            out.append({"name": name, "url": url, "height": _height(sdk.get("resolution")),
                        "bitrate": _int(sdk.get("vbitrate")), "codec": str(sdk.get("VCodec") or "")})
    if not out:  # older layout, or the reference could not be followed: names only
        flv = stream_url.get("flv_pull_url") or {}
        for name, url in flv.items():
            if isinstance(url, str) and url:
                out.append({"name": name.lower(), "url": url, "height": 0, "bitrate": 0, "codec": ""})
    for c in out:
        c["url"] = re.sub(r"^http://", "https://", c["url"])
    out = [c for c in out if REPLAY_TAG not in c["url"]]
    out.sort(key=rank, reverse=True)
    return out


def rank(c: dict) -> tuple:
    legacy = LEGACY_ORDER.index(c["name"]) if c["name"] in LEGACY_ORDER else len(LEGACY_ORDER)
    return (c["height"], c["bitrate"], -legacy, c["name"] == "origin")


def _loads(s):
    if not isinstance(s, str) or not s:
        return None
    try:
        return json.loads(s)
    except ValueError:
        return None


def _int(x) -> int:
    try:
        return int(x)
    except (TypeError, ValueError):
        return 0


def parse_page(html: str) -> dict | None:
    """The room as {id, title, display_name, candidates} if it is live, None if not. Raises PageError."""
    chunks = _chunks(html)
    room = _room_state(chunks).get("room")
    if not isinstance(room, dict):
        return None  # no room at all: not live (or no such room)
    if room.get("status") != STATUS_LIVE or _int(room.get("finish_time")) > 0:
        return None
    cands = _candidates(room.get("stream_url") or {}, "".join(chunks))  # the chunks are one text, cut anywhere
    if not cands:
        return None  # live by its status, but only a replay (or nothing) to watch
    return {
        "id": str(room.get("id_str") or "0"),
        "title": str(room.get("title") or ""),
        "display_name": str((room.get("owner") or {}).get("nickname") or ""),
        "candidates": cands,
    }


def fetch_page(login: str) -> str:
    check_stop()
    r = requests.get(room_url(login), headers=HEADERS, cookies={"__ac_nonce": uuid.uuid4().hex[:21]},
                     timeout=20)
    r.raise_for_status()
    return r.text


# ───────────────────────── Picking the stream ─────────────────────────


def choose(cands: list[dict], quality: list[str]) -> dict | None:
    """The stream to record from candidates (best first): the first name of quality that is there,
    where "best" is the best one."""
    for q in quality:
        if q == "best":
            return cands[0] if cands else None
        if q == "worst":
            return cands[-1] if cands else None
        for c in cands:
            if c["name"] == q:
                return c
    return None


def describe(c: dict) -> str:
    what = [c["name"]]
    if c["height"]:
        what.append(f"{c['height']}p")
    if c["bitrate"]:
        what.append(f"{c['bitrate'] / 1e6:.1f} Mbps")
    if c["codec"]:
        what.append(c["codec"])
    return " ".join(what)


class Douyin:
    """Live checks for Douyin rooms, one page request per room."""

    def __init__(self, interval: int, quality: list[str], min_height: int):
        self.interval, self.quality, self.min_height = interval, quality, min_height
        self.checked: dict[str, float] = {}       # when each room was last read
        self.last: dict[str, dict | None] = {}    # what it said then
        self.lock = threading.Lock()
        self.gap_until = 0.0

    def _get(self, login: str) -> dict | None:
        with self.lock:  # one request at a time, REQUEST_GAP apart
            wait = self.gap_until - time.time()
            if wait > 0:
                pause(wait)
            try:
                return parse_page(fetch_page(login))
            finally:
                self.gap_until = time.time() + REQUEST_GAP

    def expire(self, login: str) -> None:
        """Read this room again on the next check (e.g. once its recording has ended)."""
        self.checked.pop(login, None)

    def check(self, logins: list[str], force: bool = False) -> dict[str, dict | None]:
        """{login: stream info, or None if offline}. Rooms read less than interval ago give what they
        said then, unless force. A room that cannot be read is left out (its state is unknown)."""
        out: dict[str, dict | None] = {}
        for login in logins:
            check_stop()
            if not force and login in self.last and time.time() - self.checked.get(login, 0) < self.interval:
                out[login] = self.last[login]
                continue
            try:
                s = self._get(login)
            except (requests.RequestException, PageError) as e:
                log.warning("[%s] Douyin live check failed: %s", login, e)
                continue
            if s:
                s = {**s, "game": "", "created_at": "", "display_name": s["display_name"] or rid(login)}
            self.checked[login], self.last[login] = time.time(), s
            out[login] = s
        return out

    def pick(self, login: str, stream: dict) -> dict:
        """The stream to record, from stream's candidates and a few more pages (which list different
        qualities from one request to the next). All of them are read even if two say the same: a page
        may list only 720p while the room has 1080p, and a recording keeps the stream it starts with.
        Raises LookupError if none matches quality."""
        cands = list(stream.get("candidates") or [])
        best = choose(cands, self.quality)
        for _ in range(PICK_PAGES - 1):
            if best and self.min_height and best["height"] >= self.min_height:
                break  # good enough
            try:
                s = self._get(login)
            except (requests.RequestException, PageError) as e:
                log.warning("[%s] Could not read the room page again (%s); using what there is", login, e)
                break
            if not s:
                break  # ended meanwhile: try what there is, streamlink will tell
            new = choose(s["candidates"], self.quality)
            if new and (not best or rank(new) > rank(best)):
                best = new
        if not best:
            raise LookupError(f"no stream matches [douyin] quality {','.join(self.quality)!r} "
                              f"(there are: {', '.join(sorted({c['name'] for c in cands})) or 'none'})")
        if self.min_height and best["height"] < self.min_height:
            log.warning("[%s] Best stream is %s, below min_height %dp; recording it anyway", login,
                        describe(best), self.min_height)
        return best
