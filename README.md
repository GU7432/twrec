# twrec

English | [繁體中文](README_zh.md)

Watch Twitch channels, record them when they go live, and upload the recordings to the Internet Archive automatically. Pure CLI, a single Python file (`src/twrec/__init__.py`).

- Live detection: batched Twitch GQL queries (approach taken from [biliup](https://github.com/biliup/biliup)), up to 30 channels per request
- Recording: streamlink (with built-in Twitch ad filtering), optional segmenting
- Upload: talks to the IA S3 API directly; failures retry with exponential backoff and resume after a restart
- Dependencies: `streamlink`; optional `ffmpeg` (lossless remux to mp4 after recording, also for channels with uploads off)

## Usage

```sh
uv sync                       # create .venv in this directory
uv run twrec init             # generate config.toml and channels.txt
$EDITOR config.toml           # fill in IA keys: https://archive.org/account/s3.php
uv run twrec add somechannel https://www.twitch.tv/other
uv run twrec run              # monitor in the foreground; Ctrl+C stops (waits for streamlink to finish)
```

In another terminal:

```sh
uv run twrec status           # channels / recording / upload progress / failed queue
uv run twrec ls | add | rm    # manage channels; a running `run` picks changes up on its next check
uv run twrec check [channel…] # one-off live check
uv run twrec upload [--retry] # only process the upload queue (pairs with run --no-upload)
uv run twrec set-upload on|off <channel>…  # per-channel upload switch, see below
```

To keep it running, use tmux or a systemd user service running `uv run --project /path/to/twitch-recoder twrec -c /path/to/config.toml run`.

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

## Status page

```sh
uv run twrec run --web 8787   # serve the page alongside monitoring (listens on 127.0.0.1 only)
uv run twrec web 8787         # or run it separately; read-only, does not affect recording
```

It shows which channels are recording, recorded duration, time since the stream went live, per-channel write speed and bitrate, machine-wide network up/down, free disk space, IA upload progress and speed, the upload queue with failure reasons, which channels have uploading off, and history (`history.jsonl`, one entry per finished file). The page refreshes every 2 seconds.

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
- Item metadata is only written on the first upload (when the item is created)
- **Derive is sent only once**: every file is uploaded with `queue-derive=0`, so one part's derive never blocks the next.
  Once an item has no files still recording or waiting to upload, and more than `derive_delay` (default 1 hour, to allow for reconnects) has passed since its last upload, a single `derive.php` is sent for the whole item via the Tasks API.
  This matches `ia upload item p1 p2 p3`, which only derives on the last file. Items awaiting derive are kept in `derive.json` and shown by `twrec status`
- **MD5 verification**: each file's MD5 is computed before upload and sent as `Content-MD5`, so IA S3 rejects a corrupted upload (same as `ia upload --verify`).
  After upload, the MD5 IA lists for the file (metadata API) is compared with the local one: first check 10 minutes after upload, then every 30 minutes until IA lists it. On a mismatch the file is queued for upload again
- **Local retention**: with `delete_after_upload = true`, a local file is deleted only after its MD5 has been verified and `keep_hours` (default 72) have passed since upload. Files awaiting verification/deletion are kept in `verify.json` and shown by `twrec status`

## Other files

- `channels.txt`: channel list, one per line (login or URL); a trailing `no-upload` turns off uploading for that channel; `#` starts a comment
- `recordings/<channel>/`: files being recorded are named `rec_*.ts` and renamed when finished; the adjacent `*.job.json` tracks upload state
- `uploaded.jsonl`: upload log; `history.jsonl`: recording history; `twrec.log`: run log; `recordings/<channel>/streamlink.log`: streamlink output

## Notes

- Item names like `<streamer>-<date>` live in a namespace shared across all of IA. If someone else already owns an item with that name, the upload fails with 403; add a prefix to the `identifier` template
- Before uploading other people's streams, check copyright and IA's terms of use
