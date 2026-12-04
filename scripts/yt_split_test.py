"""Try uploading a file that is too long for one YouTube video against the real YouTube, with a test video.

    uv run python scripts/yt_split_test.py path/to/config.toml [--minutes 3] [--part 60] [--size-first]

Makes a test video (a counter and a tone, `--minutes` long), uploads it as private videos of at most
`--part` seconds each with the real code (too_long = "split"), then waits until YouTube has processed
them and checks their lengths. Answers:
  1. Does YouTube take an upload whose size is only told at the end (Content-Range: bytes a-b/*)?
  2. Does YouTube process a fragmented mp4?
Uses the [youtube] client and youtube_token.json of that config, and the quota of a few uploads. The videos
stay on the channel (private): delete them in YouTube Studio afterwards.
"""

import argparse
import json
import logging
import shutil
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from twrec import youtube  # noqa: E402
from twrec.config import Config  # noqa: E402
from twrec.util import UploadError  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("config")
    ap.add_argument("--minutes", type=float, default=3)
    ap.add_argument("--part", type=int, default=60, help="max_duration in seconds (default 60: 3 parts)")
    ap.add_argument("--size-first", action="store_true", help="measure each part first (the fallback)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    cfg = Config(Path(args.config))
    if why := youtube.problem(cfg):
        sys.exit(f"YouTube is not ready: {why}")
    print(subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True).stdout.splitlines()[0])
    cfg.yt_max_duration, cfg.yt_too_long = args.part, "split"
    cfg.yt_privacy, cfg.yt_notify = "private", False
    cfg.yt_title = "twrec split test {date}"
    cfg.yt_description = "Test upload by twrec (scripts/yt_split_test.py); safe to delete."
    cfg.yt_tags = ["twrec-test"]

    folder = cfg.base / "yt-split-test"
    folder.mkdir(exist_ok=True)
    media, state_file = folder / "test.mp4", folder / "state.json"
    if not media.exists():
        print(f"Making a {args.minutes:g} min test video ...")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(args.minutes * 60),
                        # 4:2:0 like Twitch (from an RGB source, x264 would make 4:4:4)
                        "-g", "60", "-bf", "2", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                        "-c:a", "aac",
                        "-movflags", "+faststart", str(media)], check=True)
    state = json.loads(state_file.read_text()) if state_file.exists() else {}  # carries on after a failure

    def save():
        state_file.write_text(json.dumps(state, indent=1))

    def progress(sent, total, phase=None, part=None):
        pass  # the log says when each part starts and ends

    # Small chunks, so that a part takes several, and all but its last go out with an unknown size
    youtube.CHUNK = 512 * 1024  # YouTube wants a multiple of 256 KiB
    unknown = {"sent": 0, "answers": []}
    plain_api = youtube.api

    def counting_api(cfg, method, url, headers=None, *a, **kw):
        r = plain_api(cfg, method, url, headers, *a, **kw)
        rng = (headers or {}).get("Content-Range", "")
        if method == "PUT" and rng.endswith("/*") and not rng.startswith("bytes */"):
            unknown["sent"] += 1
            unknown["answers"].append(r.status_code)
        return r

    youtube.api = counting_api

    if args.size_first:
        plain = youtube.upload_parts

        def size_first(cfg, job, state, *rest):
            state["split"]["known_size"] = True
            return plain(cfg, job, state, *rest)

        youtube.upload_parts = size_first

    job = {"login": "twrec-test", "name": "twrec test", "date": date.today().isoformat(),
           "stream_title": "split test", "file": media.name}
    info = None
    for attempt in (1, 2):
        try:
            info = youtube.upload(cfg, job, state, media, progress, save)
            break
        except UploadError as e:
            print(f"\nUpload failed: {e}")
            save()
            if not state.get("split", {}).get("known_size") or attempt == 2:
                sys.exit("Not finished; run this again to carry on (state is in yt-split-test/state.json)")
            print("=> 1. YouTube did NOT take an upload of unknown size; trying again with the size first")
    print()
    answers = {c: unknown["answers"].count(c) for c in sorted(set(unknown["answers"]))}
    print(f"Chunks sent with an unknown size (bytes a-b/*): {unknown['sent']}, YouTube's answers: {answers}")
    if state["split"].get("known_size"):
        print(f"=> 1. Uploaded {len(info['videos'])} parts, but only with the size told first (the fallback)")
    elif unknown["sent"] == 0:
        sys.exit("=> 1. Not tested: no chunk went out with an unknown size")
    else:
        print(f"=> 1. Uploaded {len(info['videos'])} parts with the size only told at the end: OK")
    for link in youtube.links(info):
        print("   ", link)
    (folder / "result.json").write_text(json.dumps(info, indent=1))

    print("Waiting for YouTube to process them (checking every 30 s, up to 30 min) ...")
    for _ in range(60):
        verdict = youtube.verify(cfg, info)
        print(f"  {time.strftime('%H:%M:%S')} {verdict}")
        if verdict == "ok":
            print("=> 2. YouTube processed every part, and each is as long as it should be: OK")
            print("Watch where the parts meet (the counter must go on without a jump or a repeat),")
            print("then delete the test videos in YouTube Studio.")
            shutil.rmtree(folder)
            return
        if isinstance(verdict, tuple):
            sys.exit(f"=> 2. Problem: {verdict[1]}")
        time.sleep(30)
    sys.exit("YouTube has not processed them after 30 min; look at them in YouTube Studio")


if __name__ == "__main__":
    main()
