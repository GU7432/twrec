# twrec

English | [繁體中文](README_zh.md)

Watch Twitch channels and [Douyin](#douyin) live rooms, record them when they go live, and upload the recordings to the Internet Archive and/or YouTube automatically. Pure CLI, written in Python (`src/twrec/`).

- Live detection: batched Twitch GQL queries (approach taken from [biliup](https://github.com/biliup/biliup)), up to 30 channels per request; Douyin room pages, one at a time
- Recording: streamlink (with built-in Twitch ad filtering), optional segmenting
- Upload: talks to the IA S3 API and the YouTube Data API directly; each [upload target](#upload-targets-and-youtube) is tracked separately, failures retry with exponential backoff, and files not uploaded yet are picked up again after a restart (YouTube resumes where it left off; an interrupted IA upload starts over, as IA cannot resume one)
- Dependencies: `streamlink`; `ffmpeg` with `ffprobe` unless `remux_mp4 = false` (lossless remux to mp4 after recording, also for channels with uploads off; the `.ts` is only deleted once the mp4 is known to be complete, otherwise it [needs attention](#when-a-remux-fails))

## Usage

```sh
uv sync                       # create .venv in this directory
uv run twrec init             # generate config.toml and channels.txt
$EDITOR config.toml           # fill in IA keys: https://archive.org/account/s3.php
uv run twrec add somechannel https://www.twitch.tv/other
uv run twrec run              # monitor in the foreground; q or Ctrl+C stops it, see [Stopping](#stopping)
```

In another terminal:

```sh
uv run twrec status           # channels / recording / upload progress / failed queue
uv run twrec stop             # stop the running `twrec run` cleanly, see below
uv run twrec ls | add | rm    # manage channels; a running `run` picks changes up on its next check
uv run twrec fmt-channels [--write]  # rewrite channels.txt as twitch:<login> / douyin:<room>, see below
uv run twrec check [channel…] # one-off live check
uv run twrec upload [--retry] [--no-ia|--no-youtube]  # only process the upload queue (pairs with run --no-upload)
uv run twrec set-upload [upload|ia|youtube] on|off <channel>…  # per-channel upload switches, see below
uv run twrec auth [youtube]   # show which upload targets are ready / authorize YouTube
uv run twrec files [channel…] # list every recording on disk with its state, see below
uv run twrec delete <channel> <date|file>…  # delete local recordings, see below
uv run twrec resolve <file> …  # deal with a failed mp4 remux, see below
uv run twrec web [8787] [--control]  # serve the status page (optional authenticated controls)
uv run twrec web-token [--rotate]    # show or rotate the web control token
```

To keep it running, use tmux or a systemd user service running `uv run --project /path/to/twrec twrec -c /path/to/config.toml run` (see [Stopping](#stopping) for the settings that let it stop cleanly).

## Douyin

Douyin (抖音) live rooms can be recorded next to Twitch channels. Write a room as `douyin:<room number>` or its URL; it is stored as `douyin-<room number>`, which is also its `{login}` in file and item names (`{name}` is the streamer's nickname, `{platform}` is `Douyin`):

```sh
uv run twrec add douyin:555976133980 https://live.douyin.com/123456789
uv run twrec check douyin:555976133980   # live?  ● douyin-555976133980  live  7u: 听歌  (best stream: origin 1080p 6.1 Mbps h264)
```

```toml
[douyin]
check_interval = 60   # each room is one page request: checked at most this often (seconds)
quality = "best"      # the highest resolution, then bitrate; or names in order, e.g. "origin,uhd,hd"
min_height = 0        # e.g. 1080: if the best stream is lower, read the room page again before recording
```

- Live checks read each room's page (`live.douyin.com/<room number>`), as streamlink's Douyin plugin does; no account or signed API calls are needed. A room whose stream has ended, but which Douyin still reports as live with a replay stream, counts as offline (as in biliup)
- The page lists every quality with its real resolution and bitrate (origin, uhd, hd, sd, ld, md). Which ones it lists varies between requests, and names do not always match their resolution (`origin` was seen pointing to 720p), so `best` goes by resolution and bitrate, and a recording reads 3 pages before picking its stream (fewer once `min_height` is met): a recording keeps the stream it starts with, and two pages in a row were seen listing only 720p for a 1080p room. The picked stream is logged and kept in the job as `quality`. A stream better than what the streamer sends cannot be had
- One recording is one connection to the stream. With `segment`, twrec cuts it into files at keyframes, without overlaps or gaps (see [Segmenting](#segmenting)). If the connection ends while the room is still live, twrec connects again right away instead of waiting for the next check
- Douyin sends FLV: recordings are `.flv`, remuxed to mp4 like `.ts` files (H.264 + AAC; tested at 1080p30, keyframes every 2s, so [splitting for YouTube](#files-too-long-for-one-video) works the same)
- Douyin may block requests from outside mainland China or after many requests; a room that cannot be read is logged and keeps its last state, and the other channels are not affected
- Only room URLs work, not user pages or `v.douyin.com` short links

## Upload switches

Uploading has three switches: **`upload`** (the master switch), **`ia`** and **`youtube`** (one per target). They exist with the same names at each level, and each one is independent: turning one off and on again never changes the others. A file goes to a target only if every switch for it is on, at every level.

| Level | `upload` (master) | `ia` | `youtube` |
| --- | --- | --- | --- |
| Everything: `config.toml` | `upload = false` | `[ia] enabled = false` | `[youtube] enabled = false` (the default) |
| One channel: `channels.txt` | `no-upload` | `no-ia` | `no-youtube` |
| One run: `twrec run` | `--no-upload` | `--no-ia` | `--no-youtube` |

```sh
uv run twrec set-upload off somechannel          # master switch of one channel (same as `set-upload upload off`)
uv run twrec set-upload youtube off somechannel  # only YouTube; the channel still goes to IA
uv run twrec set-upload ia on somechannel        # IA back on
uv run twrec add --no-youtube somechannel        # add a channel with a switch off (--no-upload / --no-ia / --no-youtube)
uv run twrec ls                                  # every channel's switches and where it uploads to
```

```text
config.toml: upload on · IA on · YouTube on

CHANNEL               upload   IA       YouTube  UPLOADS TO
somechannel           on       on       off      IA
other                 off      on       off      nowhere (kept locally)
```

Or edit `channels.txt` directly:

```text
somechannel no-youtube        # IA only
other no-upload no-youtube    # recorded, kept locally; when uploads are turned on again, it goes to IA only
```

What the switches do:

- **Master switch off** (`upload`, at any level): recording, segmenting, renaming and remuxing go on as usual, but the files stay in `recordings/` and are neither uploaded nor deleted. Turn it back on and they are uploaded automatically. `twrec status`, `twrec files` and the status page show them as `held` / "Not uploading"
- **A target off for a channel** (`no-ia` / `no-youtube`): that channel's files do not go there, and are not kept for it: once the other targets have them, they are done (and deleted after `keep_hours`). Turning the target back on applies to files still in the queue, not to ones that were already uploaded everywhere else
- **A target off in `config.toml`**: the same, for every channel
- **A target off for one run** (`run --no-ia`) is different: files are kept for it, as with the master switch, so a later run or `twrec upload` uploads them there. `twrec upload --no-ia` / `--no-youtube` works the same way
- A running `run` applies `channels.txt` changes immediately; a file already uploading finishes. `config.toml` changes need a restart
- By default the status page only shows the switches ("Upload off", "YouTube off" next to the channel); in [control mode](#status-page) you can toggle them from the browser too

## Uploading skipped recordings later

Recordings that were not uploaded are never thrown away, and you can upload them at any time. The `*.job.json` next to each file stays until the IA upload succeeds; as long as it exists, the file is still in the upload queue.

Depending on how uploading was turned off:

| How it was turned off | How to upload later |
| --- | --- |
| Per channel (`set-upload off`, `add --no-upload`, or `no-upload` in `channels.txt`) | First `uv run twrec set-upload on <channel>`, then run `uv run twrec upload`; or let `run` (without `--no-upload`) pick them up |
| Globally (`run --no-upload`, or `upload = false` in `config.toml`) | Run `uv run twrec upload`, or restart `run` without `--no-upload` (with `upload = false`: set it to `true` first) |

```sh
uv run twrec set-upload on somechannel   # only needed if the channel itself has uploading off
uv run twrec upload                      # processes the whole queue, then exits
uv run twrec status                      # check progress
```

- **Turn the channel back on first**: while a channel is marked `no-upload`, `twrec upload` skips it
- IA keys must be filled in `config.toml`, otherwise `twrec upload` exits immediately
- The item and date are decided when recording finishes and stored in `*.job.json`, so a file uploaded days later still goes into the item for its original date
- Don't delete or move `*.job.json`, and don't rename the media file; without it twrec doesn't know the file needs uploading, and you'd have to upload it by hand with `ia upload`

## Listing and deleting local recordings

`twrec files` lists every recording in `recordings/`, grouped by channel and date, with its size, state and item:

```sh
uv run twrec files                          # everything
uv run twrec files somechannel              # one channel
uv run twrec files --date 2026-11-28        # one day
uv run twrec files --date 2026-11-01..2026-11-15   # a date range (either end may be empty, e.g. 2026-11-20..)
```

```text
somechannel
  2026-11-27  somechannel-2026-11-27-p1.mp4    3.2 GiB  queued  → somechannel-2026-11-27
  2026-11-27  somechannel-2026-11-27-p2.mp4    1.1 GiB  failed  → somechannel-2026-11-27
  2026-11-28  somechannel-2026-11-28.mp4       2.8 GiB  uploaded, auto-delete in 70.5 h  → somechannel-2026-11-28
```

| State | Meaning |
| --- | --- |
| `recording` | being recorded |
| `remuxing` / `uploading` | being remuxed to mp4 / being uploaded |
| `queued` | waiting to upload |
| `failed` | the upload failed for every target it still has to go to, will retry automatically |
| `attention` | the mp4 remux failed; kept locally until you [deal with it](#when-a-remux-fails) |
| `held` | uploading is off for this channel; kept locally |
| `uploaded, verifying` | uploaded, waiting for IA to list it so the MD5 can be checked |
| `uploaded, auto-delete in N h` | uploaded and verified; the local copy is deleted in N hours |
| `uploaded, problem` | a target has it, but will not keep it (e.g. YouTube rejected the video); kept locally |
| `local only` | not in any queue (e.g. already uploaded with `delete_after_upload = false`) |
| `missing` | a `*.job.json` exists but its media file is gone |

`twrec delete` deletes one channel's recordings for a day, a date range, or specific files. It lists what will be deleted and asks for confirmation first:

```sh
uv run twrec delete somechannel 2026-11-28                  # every file from that day
uv run twrec delete somechannel 2026-11-01..2026-11-15      # a date range
uv run twrec delete somechannel ..2026-10-31                # everything up to and including that day
uv run twrec delete somechannel somechannel-2026-11-27-p2   # specific files (extension optional, several allowed)
uv run twrec delete somechannel 2026-11-28 -n               # preview only, delete nothing
uv run twrec delete somechannel 2026-11-28 -y               # delete without asking
```

- **Only local files are deleted; nothing already uploaded to IA is touched**
- The `*.job.json` is deleted too, so a file that was not uploaded yet will never be uploaded; you get an extra warning in that case
- Files being recorded, remuxed or uploaded right now are skipped
- The date is the item's date (the day the stream started), the same one `twrec files` shows
- Nothing is renumbered: later files in the same item continue the existing `-pN` numbering

## When a remux fails

With `remux_mp4 = true`, a recording needs attention if it could not be remuxed to a complete mp4:

- ffmpeg failed, or left out a video or audio stream that starts mid-file
- the mp4 and the `.ts` do not have the same number of packets, or this could not be checked
- the audio format (sample rate, channels or AAC profile) changes mid-file: an mp4 can only store one, so it could play at the wrong pitch and with gaps. Audio that is not AAC cannot be checked
- `ffmpeg` or `ffprobe` is missing

The mp4 is discarded. The `.ts` is kept, and it is **not uploaded, deleted or tried again by itself**, not even after a restart or by `twrec upload --retry`. The reason is in the log, `twrec status`, `twrec files` and on the status page. Other files are not affected, and the item's derive does not wait for this one. Stopping twrec during a remux is not a failure: the remux is done again on the next run, however often that happens. Only if ffmpeg or ffprobe is stopped by something else (e.g. killed by hand) does it count: the third time is treated as a failure.

Then choose one:

```sh
uv run twrec resolve somechannel-2026-11-28 --retry            # remux and check it again now, e.g. after installing ffmpeg
uv run twrec resolve somechannel-2026-11-28 --use fixed.mp4    # use an mp4 that you made
uv run twrec resolve somechannel-2026-11-28 --upload-ts        # upload the .ts itself
```

- The file can be given by its name (with or without extension) or path. Afterwards it is uploaded as usual, so only if uploads are on
- `--use` copies your mp4 and keeps the item and metadata; it also keeps the file name, unless that is already taken. If the mp4 is already next to the `.ts` under its name, it is used directly instead of copied. From then on it is handled like any recording, including automatic deletion after the upload
- **With `--use`, you must make sure that the mp4 is complete.** It is only checked to be an mp4 with video and audio, not compared with the `.ts`, since you may have re-encoded it. The `.ts` is never deleted automatically; delete it yourself once the mp4 is fine. `twrec delete` with a name **without extension**, or with a date, also deletes the mp4, so include `.ts`
- Files whose remux failed in an older version and that are not uploaded yet need attention too
- With `remux_mp4 = false`, the `.ts` is uploaded as before. Files that already need attention still have to be resolved

## Upload targets and YouTube

A recording can go to several upload targets: the Internet Archive (`[ia]`, on by default) and YouTube (`[youtube]`, off by default). Each target is tracked separately in the recording's `*.job.json`: one failing or waiting does not hold up the others, and a failed target is retried on its own. The local file is only deleted once **every** target it went to has confirmed it (IA: MD5; YouTube: finished processing) and `keep_hours` has passed since the last upload.

Which targets each channel goes to is set with the [upload switches](#upload-switches). `uv run twrec auth` shows which targets are ready, and why not.

- A target that is enabled but not set up yet (no keys, not authorized) is waited for: files are kept for it, and uploaded once it is ready. `twrec status`, `twrec auth` and the status page say what is missing
- `twrec status`, `twrec files` and the status page show each target's state per file, e.g. `IA ✓ · YouTube failed`, with links to the IA item and the video

### Setting up YouTube

1. In the [Google Cloud console](https://console.cloud.google.com/), create a project, enable the **YouTube Data API v3**, configure the OAuth consent screen, and create an OAuth client of type **Desktop app**
2. **Publish the consent screen to "In production"** (you do not need Google's verification for your own use; you will see an "unverified app" warning when authorizing). While it is in "Testing", the authorization expires after 7 days
3. Fill in `[youtube]` in `config.toml`: `enabled = true`, `client_id`, `client_secret` (or the `YT_CLIENT_ID` / `YT_CLIENT_SECRET` environment variables)
4. Run `uv run twrec auth youtube` and open the URL it prints with the Google account of the YouTube channel. On a machine without a browser, open it anywhere: the last page (`http://127.0.0.1:…`) will not load there, so copy its URL from the address bar and paste it into the terminal. Or forward the port: `--port 8090` with `ssh -L 8090:127.0.0.1:8090`
5. The token is saved to `youtube_token.json` (only readable by you; keep it private). A running `twrec run` picks it up by itself

```toml
[youtube]
enabled = true
client_id = "….apps.googleusercontent.com"
client_secret = "…"
title = "{name} {date}{part_suffix} | {title}"   # cut to 100 characters
description = "{platform} stream by {name} on {date}\n{title}"   # {platform}: Twitch or Douyin
tags = ["{login}", "{platform}", "VOD"]
category_id = "20"           # 20 = Gaming
privacy = "private"          # private / unlisted / public
made_for_kids = false
notify_subscribers = false
max_duration = "11h55m"      # longest file uploaded as one video (at most 12h); "" or 0 = no check
too_long = "split"           # longer files: "split" (cut into parts) or "block" (not uploaded)
```

Templates have the same variables as the IA ones, plus `{part}` (the part number) and `{part_suffix}` (` p2` etc., empty for a file without a part number). Each file becomes one video: with `segment`, one video per segment.

### Files too long for one video

YouTube takes videos of up to 12 hours (and 256 GB), and only says no once the whole file has been uploaded. So before a YouTube upload, twrec reads the file's length with ffprobe (once per file). A file longer than `max_duration` (default `11h55m`, a little under 12 hours to allow for timestamp differences) or larger than 256 GB is handled according to `too_long`:

- **`"split"`** (the default): the file is uploaded as several videos, as few as needed, of about the same length, with ` (1/2)`, ` (2/2)` etc. added to the title and "Part 1 of 2" to the description. Together they are **exactly the original**: every video and audio packet is in exactly one part, copied as it is (not re-encoded), with nothing missing and nothing in two parts. Each part is cut just before a keyframe, so each one starts with a whole picture
  - **Nothing is written to disk**: for each part, ffmpeg reads that stretch of the file and writes it to a pipe as a fragmented mp4 (a plain mp4 cannot be written to a pipe), which is uploaded as it comes. So it costs as much disk I/O as uploading the file whole, and no extra space. The original is left alone, and IA still gets it whole
  - **Checked before it becomes a video**: YouTube only makes an upload into a video once its last bytes arrive, and those are only sent after ffmpeg finished and the part was checked: ffmpeg lists every packet it read (with the original timestamps), which has to show that it read past both ends of the part, that the part starts with a keyframe and has exactly the packets it should (ffprobe counts those that were sent), and, for the last part, that all parts together have as many packets as the original. Otherwise the part is not finished, the error is shown, and it is tried again later. Once YouTube has processed the videos, each has to be as long as its part, or the file is marked `uploaded, problem` and kept
  - **Carries on after a failure or restart**: parts already uploaded are not uploaded again, and the upload of a part carries on where it was. ffmpeg makes the same bytes every time; a hash of what was sent before makes sure of that, and if they differ (e.g. ffmpeg was updated in between), that part starts over
  - YouTube is not told the size of a part until its end. Should it not take that, each part is read once more first, only to learn its size (still nothing written); the status then shows "Preparing YouTube part 1/2"
  - While uploading, `twrec status` and the status page show which part (`→ YouTube (part 1/2)`). The file counts as on YouTube once every part has been processed; the status page links to every part
  - Needs **FFmpeg 5.0 or later** (its noise bitstream filter drops the packets outside a part by their timestamps). With an older one, the file is marked blocked with that reason until ffmpeg is updated and it is retried; `twrec run` warns at the start
  - From a `.ts` (with `remux_mp4 = false`), the packets are framed as in an mp4 (as when remuxing), and counting the original's packets takes one more read of the file
- **`"block"`**: the file is not uploaded to YouTube at all, so no bandwidth or quota is used. Its YouTube target is marked failed and **blocked**, with its length and why, in the log, `twrec status` ("Blocked …") and the status page ("YouTube failed · blocked"). It is not retried by itself and the local file is kept. Either change `too_long` or `max_duration` (the next pass tries again by itself), retry it by hand (`twrec upload --retry`, or "Retry now" on the page), or upload it yourself and delete it with `twrec delete`

Without ffprobe (or if it cannot read the length), the file is uploaded as it is, with a warning in the log. Setting `segment` while recording keeps files short in the first place.

How uploading works:

- Resumable uploads in 64 MiB chunks. After a dropped connection it carries on from where YouTube has it; the session is kept in the job, so this works after a restart too, and a finished upload is never made into a second video
- After uploading, twrec checks every 30 minutes whether YouTube has processed the video. If YouTube rejects it (e.g. as a duplicate) or processing fails, the local file is kept and marked `uploaded, problem`; nothing is uploaded again by itself. Look at it, then delete the file with `twrec delete`
- When the daily API quota is used up (`quotaExceeded`), the upload is tried again after the quota resets at midnight Pacific time; `uploadLimitExceeded` (the channel's own upload limit) waits 6 hours

Limits to know about:

- **API projects that have not passed Google's audit can only upload private videos**: YouTube locks them to private, whatever `privacy` says. To publish, change the video by hand in YouTube Studio, or apply for the [audit](https://support.google.com/youtube/contact/yt_api_form)
- **Quota**: every project gets a daily quota, and each upload uses part of it (how much has changed over time; see Google's quota calculator). It is shared by every program using the same project
- An account that is not [phone-verified](https://www.youtube.com/verify) cannot upload videos longer than 15 minutes. Videos can be up to 12 hours (or 256 GB): see [Files too long for one video](#files-too-long-for-one-video)
- Before uploading other people's streams, check copyright; Content ID claims and strikes go to your channel

## Stopping

Press **q** (like ffmpeg) or **Ctrl+C** in the terminal of `twrec run` (q only while it runs in the foreground of a terminal, not in the background or under systemd). From another shell, `twrec stop` does the same (`-c` points it at the same config, as with every command); so do `kill` (SIGTERM) and closing the terminal (SIGHUP, unless started with `nohup`).

```sh
uv run twrec stop              # stop cleanly and follow it until it is gone
uv run twrec stop --now        # do not wait for streamlink to clean up (like pressing q / Ctrl+C twice)
uv run twrec stop --leftovers  # stop streamlink/ffmpeg left behind by an earlier twrec run (e.g. after kill -9)
```

What happens:

1. Every recording is told to stop at once (one SIGINT to each streamlink). streamlink closes its file right away, then cleans up, which can take it a minute or two. twrec waits up to `stop_timeout` (default 30 s) for all of them together, and says every 5 s what it is waiting for (so do `twrec stop` and the status page)
2. After `stop_timeout`, or when asked a **second time**: streamlink gets a second SIGINT, which makes it skip its cleanup; 5 s later, whatever is left is killed. Nothing recorded is lost either way: the file was closed in step 1
3. A **third** time exits at once (still without leaving streamlink behind). The recordings are kept and finished by the next run

Every recording is then finished as usual (renamed, numbered) and uploaded by the next run. An upload in progress is given up without counting as a failed attempt, and picked up again on the next run (YouTube resumes where it left off; IA starts over, as IA cannot resume an upload); a remux in progress is done again too, without counting towards [needing attention](#when-a-remux-fails). Afterwards no streamlink, ffmpeg or ffprobe of twrec is left running.

Only `kill -9` (or a crash) can leave streamlink running: it then keeps recording, and twrec does not touch that file until it is done. `twrec status` and the next `twrec run` list such processes; `twrec stop --leftovers` stops them the same way.

With systemd, let twrec do this itself:

```ini
[Service]
ExecStart=/usr/bin/uv run --project /path/to/twrec twrec -c /path/to/config.toml run
KillMode=mixed        # SIGTERM goes to twrec only; it stops streamlink and ffmpeg itself
TimeoutStopSec=90     # more than stop_timeout + 15 s; only then does systemd kill everything
```

## Status page

```sh
uv run twrec run --web 8787             # serve the page alongside monitoring (read-only, binds 127.0.0.1)
uv run twrec web 8787                   # or run it separately; read-only by default
uv run twrec web 8787 --control         # enable control mode (requires sign-in)
uv run twrec run --web 8787 --control   # watcher + control mode
uv run twrec web-token [--rotate]       # show or regenerate the control token
```

It shows which channels are recording, recorded duration, time since the stream went live, per-channel write speed and bitrate, machine-wide network up/down, free disk space, upload progress and speed, the upload queue with failure reasons, which channels have uploading off, and history (`history.jsonl`, one entry per finished file). The page refreshes every 2 seconds.

**Files on disk** lists every local recording with the same date, size, state and item as `twrec files` (see the state table above), grouped by channel. You can filter by channel and date range; failed files also show the reason and when they will be retried. This list refreshes every 10 seconds. Files can never be downloaded or played from the page.

### Control mode

By default the status page is strictly read-only. To allow managing channels and recordings from the browser, enable control mode in `config.toml` (`[web] control = true`) or pass `--control` to `twrec web` / `twrec run --web`:

```toml
[web]
control = true       # allow changes from the status page (always requires sign-in)
public_view = true   # set to false to require sign-in before viewing the page too
```

- **Sign-in**: the first time control mode starts, twrec generates a random 32-byte token in `web_token` (mode `0600`) and prints a one-time sign-in link on startup. Show or rotate the token anytime with `twrec web-token [--rotate]` (rotating immediately signs out every browser). Sessions use `HttpOnly; SameSite=Strict` cookies with CSRF + Origin checks and lock out after 5 wrong attempts for 10 minutes
- **What you can do**: add/remove channels, toggle per-channel `upload` / `IA` / `YouTube` switches, retry failed uploads now, delete selected local files (with confirmation for unuploaded files), resolve failed mp4 remuxes (remux in background, upload `.ts`, or pick an existing `.mp4` in the channel's folder), and authorize YouTube. Every change is recorded in `actions.jsonl` and `twrec.log` and shown under **Activity**
- **What stays in the CLI**: editing `config.toml`, downloading/playing recordings, and uploading arbitrary paths are not exposed on the web

By default it listens on `127.0.0.1`, so only the local machine can open it. To access it from another device, prefer `tailscale serve` or a reverse proxy with HTTPS instead of exposing an unencrypted port directly. For LAN-only viewing:

```sh
uv run twrec run --web 0.0.0.0:8787   # then open http://<this machine's LAN IP>:8787/
```

## Segmenting

`segment = "2h"` splits long streams into multiple files, so each part can start uploading as soon as it is done, disk usage stays lower, and a failed upload only needs to resend one part.
When a segment is about to end, the **next segment's streamlink starts first**, and the old one keeps recording for `segment_overlap` more seconds (default 15).
Adjacent parts therefore overlap by a few seconds and nothing is lost.

Douyin rooms are segmented differently, as streamlink cannot cut their FLV stream: a recording is one connection, and twrec cuts what it receives into files itself, right before a video keyframe. Every frame goes into exactly one file, so the parts neither overlap nor miss anything, and `segment_overlap` does not apply. Each part starts with a keyframe and can be played and remuxed on its own; the length counts the video's own time, so timestamp jumps in the stream do not make parts shorter or longer.

## IA naming

The default is equivalent to:

```sh
ia upload <streamer>-<YYYY-MM-DD> <file.mp4> \
  --metadata="mediatype:movies" --metadata="title:<streamer> VOD - <YYYY-MM-DD>" \
  --metadata="creator:<streamer>" --metadata="date:<YYYY-MM-DD>" \
  --metadata="subject:VOD;livestream;<streamer>"
```

- The date is the stream start time in the `timezone` setting (e.g. `"Asia/Taipei"`; empty = system time zone). A stream that runs past midnight still belongs to the day it started
- All files from the same streamer on the same day go into the same item
- **Reconnects continue the same item**: a recording that starts within `reconnect_window` (default 30 minutes) of the channel's previous one ending reuses its item and date, so a restart after midnight is not counted as the next day. Tracked in `items.json`; `0` turns it off
- File names: a single file is `<streamer>-<date>.mp4`; with segmenting, or from the second file in an item onward (e.g. a re-recording after a disconnect, or a second stream the same day), names get `-p1`, `-p2`…. Numbers are tracked in `parts.json`
- Naming can be changed with templates in the `[ia]` section of `config.toml` (`identifier`, `filename`, `title`, `subject`)
- **Other files on IA are never overwritten**: before uploading, twrec checks which files the item already has. If one has the same name but different content, the first 8 characters of the MD5 are added to the uploaded file's name (the local file keeps its name); if the content is the same, it is not uploaded again; if the list cannot be fetched, the upload is retried later. Only a re-upload after a failed MD5 check replaces a file: the bad copy on IA. Uploads also ask IA to keep any replaced version (`x-archive-keep-old-version`)
- Item metadata is only written on the first upload (when the item is created)
- **Derive is sent only once**: every file is uploaded with `queue-derive=0`, so one part's derive never blocks the next.
  Once an item has no files still recording or waiting to upload (not counting those that need attention), and more than `derive_delay` (default 1 hour, to allow for reconnects) has passed since its last upload, a single `derive.php` is sent for the whole item via the Tasks API.
  This matches `ia upload item p1 p2 p3`, which only derives on the last file. Items awaiting derive are kept in `derive.json` and shown by `twrec status`
- **MD5 verification**: each file's MD5 is computed before upload and sent as `Content-MD5`, so IA S3 rejects a corrupted upload (same as `ia upload --verify`).
  After upload, the MD5 IA lists for the file (metadata API) is compared with the local one: first check 10 minutes after upload, then every 30 minutes until IA lists it. On a mismatch the file is queued for upload again
- **Local retention**: with `delete_after_upload = true` (top level of `config.toml`; older configs have it in `[ia]`, which still works), a local file is deleted only after every target has verified it and `keep_hours` (default 72) have passed since the last upload. Files awaiting verification/deletion are kept in `verify.json` and shown by `twrec status`

## Item hook and timing

Each file notes the wall-clock time its first data arrived (`media_start`, seconds since the epoch, to within 0.2 s), so it can be lined up with other things that happened during the stream, such as a chat log. A file's recording starts (`start`) a few seconds before that. Both are in its `*.job.json` and `history.jsonl` entry, together with when the stream went live (`stream_started_at`, Twitch only), its part number, and `changes`: when the title or category changed while it recorded (`t`, `title`, `game`; to within `check_interval`).

`[hooks] item_done` is a command run once an item is complete: none of its files is still recording or waiting to be remuxed, and `reconnect_window` has passed since its channel last recorded. Its last argument is the path of the item's manifest, `manifests/<identifier>.json`: the item's files in order, each with its `history.jsonl` entry and where it is now (`path`, the mp4 once remuxed), plus `overlap`, how many seconds consecutive files overlap (Twitch: `segment_overlap`; Douyin: 0). It runs in the upload worker, so uploads wait for it; its output goes to `hooks.log`. If it fails it is tried again 10 and 20 minutes later; items waiting for it are kept in `hooks.json`. A file added to the item afterwards (e.g. a second stream the same day, with the default `identifier`) runs it again with every file.

## Other files

- `channels.txt`: channel list, one per line as `<platform>:<id>` (`twitch:<login>`, `douyin:<room number>`), optionally followed by the switches that are off (`no-upload`, `no-ia`, `no-youtube`); `#` starts a comment.
  `twrec add` also takes URLs and bare Twitch logins and writes them in this format. Lines written before (a bare login is a Twitch channel, URLs) still work; `twrec fmt-channels` shows how it would rewrite them, `--write` rewrites them (the old file is kept as `channels.txt.bak`; the channels, their switches, file names and item names stay the same)
- `recordings/<channel>/`: files being recorded are named `rec_*.ts` (`rec_*.flv` for Douyin) and renamed when finished; the adjacent `*.job.json` tracks upload state
- `uploaded.jsonl`: upload log, one entry per file and target; `youtube_token.json`: YouTube authorization (private); `web_token`: web control token (private); `actions.jsonl`: web control activity log; `history.jsonl`: recording history; `twrec.log`: run log; `recordings/<channel>/streamlink.log`: streamlink output

## Notes

- How twrec stops, and what happens to recordings and uploads: see [Stopping](#stopping)
- Item names like `<streamer>-<date>` live in a namespace shared across all of IA. If someone else already owns an item with that name, the upload fails with 403; add a prefix to the `identifier` template
- Before uploading other people's streams, check copyright and IA's terms of use
