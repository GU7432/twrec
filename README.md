# twrec

English | [繁體中文](README_zh.md)

Watch Twitch channels, record them when they go live, and upload the recordings to the Internet Archive automatically. Pure CLI, written in Python (`src/twrec/`).

- Live detection: batched Twitch GQL queries (approach taken from [biliup](https://github.com/biliup/biliup)), up to 30 channels per request
- Recording: streamlink (with built-in Twitch ad filtering), optional segmenting
- Upload: talks to the IA S3 API directly; failures retry with exponential backoff; files not uploaded yet are picked up again after a restart (an interrupted upload starts over, as IA cannot resume one)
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
uv run twrec check [channel…] # one-off live check
uv run twrec upload [--retry] # only process the upload queue (pairs with run --no-upload)
uv run twrec set-upload on|off <channel>…  # per-channel upload switch, see below
uv run twrec files [channel…] # list every recording on disk with its state, see below
uv run twrec delete <channel> <date|file>…  # delete local recordings, see below
uv run twrec resolve <file> …  # deal with a failed mp4 remux, see below
```

To keep it running, use tmux or a systemd user service running `uv run --project /path/to/twrec twrec -c /path/to/config.toml run` (see [Stopping](#stopping) for the settings that let it stop cleanly).

## Per-channel upload switch

`run --no-upload` turns uploading off for everything. To turn it off for only some channels:

```sh
uv run twrec add --no-upload somechannel     # add a channel that is recorded but not uploaded
uv run twrec set-upload off somechannel      # turn uploading off for an existing channel
uv run twrec set-upload on somechannel       # turn it back on
uv run twrec ls                              # channels with uploading off are marked "(no upload)"
```

Or edit `channels.txt` directly and add `no-upload` after the channel:

```text
somechannel
other no-upload   # recorded, not uploaded
```

- With uploading off, the channel is still recorded and its files go through segmenting and renaming as usual, but they stay in `recordings/` and are not uploaded or deleted
- Turn it back on and the files kept on disk are uploaded automatically
- A running `run` applies the change immediately. A file already uploading finishes; later files are kept on disk
- `twrec upload` skips these channels too. `twrec status` and the status page show their files as "Not uploading"
- The status page only shows the switch state; changes are made through the CLI or `channels.txt`

## Uploading skipped recordings later

Recordings that were not uploaded are never thrown away, and you can upload them at any time. The `*.job.json` next to each file stays until the IA upload succeeds; as long as it exists, the file is still in the upload queue.

Depending on how uploading was turned off:

| How it was turned off | How to upload later |
| --- | --- |
| Per channel (`set-upload off`, `add --no-upload`, or `no-upload` in `channels.txt`) | First `uv run twrec set-upload on <channel>`, then run `uv run twrec upload`; or let `run` (without `--no-upload`) pick them up |
| Globally (`run --no-upload`) | Run `uv run twrec upload`, or restart `run` without `--no-upload` |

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
| `failed` | upload failed, will retry automatically |
| `attention` | the mp4 remux failed; kept locally until you [deal with it](#when-a-remux-fails) |
| `held` | uploading is off for this channel; kept locally |
| `uploaded, verifying` | uploaded, waiting for IA to list it so the MD5 can be checked |
| `uploaded, auto-delete in N h` | uploaded and verified; the local copy is deleted in N hours |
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

Every recording is then finished as usual (renamed, numbered) and uploaded by the next run. An upload in progress is given up and starts again on the next run (IA cannot resume an upload; it does not count as a failed attempt); a remux in progress is done again too, without counting towards [needing attention](#when-a-remux-fails). Afterwards no streamlink, ffmpeg or ffprobe of twrec is left running.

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
uv run twrec run --web 8787   # serve the page alongside monitoring (listens on 127.0.0.1 only)
uv run twrec web 8787         # or run it separately; read-only, does not affect recording
```

It shows which channels are recording, recorded duration, time since the stream went live, per-channel write speed and bitrate, machine-wide network up/down, free disk space, IA upload progress and speed, the upload queue with failure reasons, which channels have uploading off, and history (`history.jsonl`, one entry per finished file). The page refreshes every 2 seconds.

**Files on disk** lists every local recording with the same date, size, state and item as `twrec files` (see the state table above), grouped by channel. You can filter by channel and date range; failed files also show the reason and when they will be retried. This list refreshes every 10 seconds. It is view only: files can't be downloaded, played or deleted from the page; use `twrec delete` to delete them.

By default it listens on `127.0.0.1`, so only the local machine can open it. To view it from a phone or computer on the same LAN, listen on all interfaces:

```sh
uv run twrec run --web 0.0.0.0:8787   # then open http://<this machine's LAN IP>:8787/
```

The page has no password: anyone on the same LAN can see it (view only — no controls, and IA keys are never shown). If a firewall is enabled, allow the port.

## Segmenting

`segment = "2h"` splits long streams into multiple files, so each part can start uploading as soon as it is done, disk usage stays lower, and a failed upload only needs to resend one part.
When a segment is about to end, the **next segment's streamlink starts first**, and the old one keeps recording for `segment_overlap` more seconds (default 15).
Adjacent parts therefore overlap by a few seconds and nothing is lost.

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
- **Local retention**: with `delete_after_upload = true`, a local file is deleted only after its MD5 has been verified and `keep_hours` (default 72) have passed since upload. Files awaiting verification/deletion are kept in `verify.json` and shown by `twrec status`

## Other files

- `channels.txt`: channel list, one per line (login or URL); a trailing `no-upload` turns off uploading for that channel; `#` starts a comment
- `recordings/<channel>/`: files being recorded are named `rec_*.ts` and renamed when finished; the adjacent `*.job.json` tracks upload state
- `uploaded.jsonl`: upload log; `history.jsonl`: recording history; `twrec.log`: run log; `recordings/<channel>/streamlink.log`: streamlink output

## Notes

- How twrec stops, and what happens to recordings and uploads: see [Stopping](#stopping)
- Item names like `<streamer>-<date>` live in a namespace shared across all of IA. If someone else already owns an item with that name, the upload fails with 403; add a prefix to the `identifier` template
- Before uploading other people's streams, check copyright and IA's terms of use
