"""The item_done hook and the manifest it gets."""

import json
import shlex
import sys
import time

import pytest

import twrec.hooks
from conftest import MEDIA, load

# Saves its argument and the manifest; fails while a file named "fail" is next to it
HOOK = f"""#!{sys.executable}
import json, pathlib, sys
here = pathlib.Path(__file__).parent
calls = here / "calls.jsonl"
with open(calls, "a") as f:
    f.write(json.dumps({{"arg": sys.argv[1], "manifest": json.loads(pathlib.Path(sys.argv[1]).read_text())}}) + "\\n")
sys.exit(1 if (here / "fail").exists() else 0)
"""


@pytest.fixture
def hooked(make_cfg, tmp_path):
    def make(top="remux_mp4 = false"):
        script = tmp_path / "hook" / "hook.py"
        script.parent.mkdir()
        script.write_text(HOOK)
        cmd = shlex.join([sys.executable, str(script)])
        return make_cfg(top, ia=f"\n[hooks]\nitem_done = {json.dumps(cmd)}\n")
    return make


def calls(tmp_path):
    p = tmp_path / "hook" / "calls.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def recorded(cfg, ident="foo-2026-01-02", login="foo", parts=((1, ".mp4", 1000.0), (2, ".mp4", 2790.0))):
    """Files of an item as twrec leaves them: on disk, in history.jsonl and queued for the hook."""
    folder = cfg.output_dir / login
    folder.mkdir(parents=True, exist_ok=True)
    with open(cfg.history_file, "a") as f:
        for part, suffix, media_start in reversed(parts):  # out of order: the manifest sorts them
            (folder / f"{ident}-p{part}{suffix}").write_bytes(MEDIA)
            f.write(json.dumps({"identifier": ident, "login": login, "name": "Foo", "part": part,
                                "file": f"{ident}-p{part}.ts", "start": media_start - 3,
                                "media_start": media_start, "end": media_start + 1800}) + "\n")
    twrec.hooks.queue_item(cfg, {"identifier": ident, "login": login, "date": "2026-01-02"})


def test_hook_runs_once_an_item_is_complete_with_its_files_in_order(hooked, tmp_path):
    cfg = hooked()
    recorded(cfg)
    assert twrec.hooks.run_due(cfg, set())
    [call] = calls(tmp_path)
    assert call["arg"] == str(cfg.manifests_dir / "foo-2026-01-02.json")
    m = call["manifest"]
    assert (m["identifier"], m["login"], m["platform"], m["overlap"]) == ("foo-2026-01-02", "foo", "twitch", 15)
    assert [f["part"] for f in m["files"]] == [1, 2]
    assert [f["media_start"] for f in m["files"]] == [1000.0, 2790.0]
    # remuxed since: found as .mp4
    assert m["files"][0]["path"] == str(cfg.output_dir / "foo" / "foo-2026-01-02-p1.mp4")
    assert load(cfg.hooks_file) == {}
    assert not twrec.hooks.run_due(cfg, set())  # done: not again
    assert len(calls(tmp_path)) == 1


def test_hook_waits_while_the_item_may_still_get_files(hooked, tmp_path, make_job):
    cfg = hooked("remux_mp4 = true")
    recorded(cfg)
    assert not twrec.hooks.run_due(cfg, {"foo-2026-01-02"})  # still recording
    cfg.items_file.write_text(json.dumps({"foo": {"identifier": "foo-2026-01-02", "last": time.time() - 60}}))
    assert not twrec.hooks.run_due(cfg, set())  # a reconnect may still join it
    cfg.items_file.write_text(json.dumps({"foo": {"identifier": "foo-2026-01-02", "last": time.time() - 3600}}))
    job = make_job(cfg, status="ready", identifier="foo-2026-01-02")
    assert not twrec.hooks.run_due(cfg, set())  # a .ts not yet remuxed
    job.unlink()
    assert twrec.hooks.run_due(cfg, set())
    assert len(calls(tmp_path)) == 1


def test_failed_hook_is_tried_again_later_then_given_up(hooked, tmp_path, clock):
    cfg = hooked()
    recorded(cfg)
    (tmp_path / "hook" / "fail").touch()
    for n in range(1, twrec.hooks.TRIES + 1):
        assert twrec.hooks.run_due(cfg, set())
        assert not twrec.hooks.run_due(cfg, set())  # not right away
        assert load(cfg.hooks_file)["foo-2026-01-02"]["attempts"] == n
        clock.now += twrec.hooks.RETRY_AFTER * n
    assert not twrec.hooks.run_due(cfg, set())  # given up
    assert len(calls(tmp_path)) == twrec.hooks.TRIES
    assert "exit status 1" in load(cfg.hooks_file)["foo-2026-01-02"]["error"]
    recorded(cfg, parts=((3, ".ts", 5000.0),))  # a new file: tried again
    (tmp_path / "hook" / "fail").unlink()
    assert twrec.hooks.run_due(cfg, set())
    assert [f["part"] for f in calls(tmp_path)[-1]["manifest"]["files"]] == [1, 2, 3]


def test_no_hook_no_queue(make_cfg):
    cfg = make_cfg()
    twrec.hooks.queue_item(cfg, {"identifier": "foo-2026-01-02", "login": "foo", "date": "2026-01-02"})
    assert not cfg.hooks_file.exists()
    assert not twrec.hooks.run_due(cfg, set())
