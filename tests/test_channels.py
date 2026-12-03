"""channels.txt parsing and editing."""

from types import SimpleNamespace

import pytest

import twrec.cli
import twrec.config


ON, OFF = frozenset(), frozenset({twrec.config.ALL})


@pytest.mark.parametrize("line, expected", [
    ("foo", ("foo", ON)),
    ("  Foo  # comment", ("foo", ON)),
    ("https://www.twitch.tv/Foo_1/", ("foo_1", ON)),
    ("foo no-upload", ("foo", OFF)),
    ("foo NO-UPLOAD # comment", ("foo", OFF)),
    ("foo # no-upload", ("foo", ON)),
    ("foo no-youtube", ("foo", {"youtube"})),
    ("foo no-ia No-YouTube", ("foo", {"ia", "youtube"})),
    ("foo no-such-target", ("foo", ON)),
    ("", None),
    ("# foo", None),
])
def test_parse_channel_line(line, expected):
    assert twrec.config.parse_channel_line(line) == expected


def test_first_line_wins_and_order_is_kept(tmp_path):
    path = tmp_path / "channels.txt"
    path.write_text("b no-upload\na\nB\n")
    assert list(twrec.config.read_channel_opts(path).items()) == [("b", OFF), ("a", ON)]


def test_missing_channels_file(tmp_path):
    path = tmp_path / "channels.txt"
    assert twrec.config.read_channels(path) == []
    assert twrec.config.set_channel_upload(path, {"foo"}, False) == []
    assert not path.exists()


def test_set_channel_upload_preserves_other_lines_and_comments(tmp_path):
    path = tmp_path / "channels.txt"
    path.write_text("# my list\n\nfoo  # friend\nhttps://twitch.tv/bar\n")
    assert twrec.config.set_channel_upload(path, {"foo", "bar"}, False) == ["foo", "bar"]
    assert path.read_text() == "# my list\n\nfoo no-upload  # friend\nhttps://twitch.tv/bar no-upload\n"
    assert twrec.config.set_channel_upload(path, {"foo"}, False) == []
    assert twrec.config.set_channel_upload(path, {"foo"}, True) == ["foo"]
    assert twrec.config.read_channel_opts(path) == {"foo": ON, "bar": OFF}
    assert "# friend" in path.read_text()


def test_add_and_rm_commands(make_cfg):
    cfg = make_cfg()
    cfg.channels_file.write_text("# keep\nfoo")  # no trailing newline
    args = SimpleNamespace(config=str(cfg.path), channels=["FOO", "twitch.tv/Bar", "bar"], no_upload=True,
                           target=None)
    twrec.cli.cmd_add(args)
    assert cfg.channels_file.read_text() == "# keep\nfoo\nbar no-upload\n"
    twrec.cli.cmd_rm(SimpleNamespace(config=str(cfg.path), channels=["foo"]))
    assert cfg.channels_file.read_text() == "# keep\nbar no-upload\n"


def test_unlisted_channels_default_to_upload_on(make_cfg):
    cfg = make_cfg()
    cfg.channels_file.write_text("foo no-upload\n")
    assert not cfg.upload_on("foo")
    assert cfg.upload_on("someone_else")


@pytest.mark.parametrize("before, on, switch, after", [
    ("foo", False, "youtube", "foo no-youtube"),
    ("foo no-youtube", True, "youtube", "foo"),
    ("foo no-youtube", False, "ia", "foo no-ia no-youtube"),  # each switch on its own
    ("foo no-upload", True, "youtube", "foo no-upload"),  # unchanged: the master switch stays off
    ("foo no-upload no-youtube", True, None, "foo no-youtube"),  # master on: YouTube stays off
    ("foo no-ia", False, None, "foo no-upload no-ia"),
    ("foo no-ia", False, "upload", "foo no-upload no-ia"),  # "upload" is the master switch's name
    ("foo quiet no-ia  # x", False, "youtube", "foo quiet no-ia no-youtube  # x"),  # other words are kept
])
def test_switches_are_independent(tmp_path, before, on, switch, after):
    path = tmp_path / "channels.txt"
    path.write_text(before + "\n")
    changed = twrec.config.set_channel_upload(path, {"foo"}, on, switch)
    assert path.read_text() == after + "\n"
    assert changed == ([] if before == after else ["foo"])


def test_channel_targets(make_cfg):
    cfg = make_cfg(ia="[youtube]\nenabled = true")
    cfg.channels_file.write_text("a\nb no-youtube\nc no-upload\nd no-ia\n")
    assert [cfg.channel_targets(l) for l in "abcde"] == [
        ["ia", "youtube"], ["ia"], [], ["youtube"], ["ia", "youtube"]]
    assert make_cfg().targets == ["ia"]  # YouTube is off unless enabled


def test_channel_targets_follow_every_switch(make_cfg):
    cfg = make_cfg(ia="[youtube]\nenabled = true")
    cfg.channels_file.write_text("a\nb no-upload no-youtube\n")
    assert cfg.channel_switches("b") == {"upload": False, "ia": True, "youtube": False}
    assert cfg.channel_targets("b") == []
    twrec.config.set_channel_upload(cfg.channels_file, {"b"}, True)
    assert cfg.channel_targets("b") == ["ia"]  # the YouTube switch was kept while uploads were off
    master_off = make_cfg(top="remux_mp4 = false\nupload = false", ia="[youtube]\nenabled = true")
    assert master_off.channel_targets("a") == [] and master_off.targets == ["ia", "youtube"]


def test_add_set_upload_and_ls(make_cfg, capsys):
    cfg = make_cfg(ia="[youtube]\nenabled = true")
    cfg.channels_file.write_text("")
    add = dict(config=str(cfg.path), no_upload=False, no_ia=False, no_youtube=False)
    twrec.cli.cmd_add(SimpleNamespace(**{**add, "channels": ["foo"], "no_youtube": True}))
    twrec.cli.cmd_add(SimpleNamespace(**{**add, "channels": ["bar"], "no_upload": True, "no_ia": True}))
    assert cfg.channels_file.read_text() == "foo no-youtube\nbar no-upload no-ia\n"

    def set_upload(*words):
        twrec.cli.cmd_set_upload(SimpleNamespace(config=str(cfg.path), words=list(words)))

    set_upload("on", "bar")  # the master switch, as before there were several targets
    set_upload("youtube", "off", "bar")
    set_upload("IA", "on", "bar")
    assert cfg.channels_file.read_text() == "foo no-youtube\nbar no-youtube\n"
    with pytest.raises(SystemExit):
        set_upload("twitter", "off", "bar")
    capsys.readouterr()
    twrec.cli.cmd_ls(SimpleNamespace(config=str(cfg.path)))
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "config.toml: upload on · IA on · YouTube on"
    assert out[3].split() == ["foo", "on", "on", "off", "IA"]
    assert out[4].split() == ["bar", "on", "on", "off", "IA"]
