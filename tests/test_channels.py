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
    ("twitch:Foo no-ia", ("foo", {"ia"})),
    ("TWITCH:foo", ("foo", ON)),
    ("douyin:123 no-upload", ("douyin-123", OFF)),
    ("youtube:foo", None),  # a platform twrec does not know is not read as a Twitch login
    ("twitch:not-a-login", None),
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
    # The lines that change are written in the <platform>:<id> format
    assert path.read_text() == "# my list\n\ntwitch:foo no-upload  # friend\ntwitch:bar no-upload\n"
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
    assert cfg.channels_file.read_text() == "# keep\nfoo\ntwitch:bar no-upload\n"
    twrec.cli.cmd_rm(SimpleNamespace(config=str(cfg.path), channels=["foo"]))
    assert cfg.channels_file.read_text() == "# keep\ntwitch:bar no-upload\n"


def test_unlisted_channels_default_to_upload_on(make_cfg):
    cfg = make_cfg()
    cfg.channels_file.write_text("foo no-upload\n")
    assert not cfg.upload_on("foo")
    assert cfg.upload_on("someone_else")


@pytest.mark.parametrize("before, on, switch, after", [
    ("foo", False, "youtube", "twitch:foo no-youtube"),
    ("foo no-youtube", True, "youtube", "twitch:foo"),
    ("foo no-youtube", False, "ia", "twitch:foo no-ia no-youtube"),  # each switch on its own
    ("foo no-upload", True, "youtube", "foo no-upload"),  # unchanged: the master switch stays off
    ("foo no-upload no-youtube", True, None, "twitch:foo no-youtube"),  # master on: YouTube stays off
    ("foo no-ia", False, None, "twitch:foo no-upload no-ia"),
    ("foo no-ia", False, "upload", "twitch:foo no-upload no-ia"),  # "upload" is the master switch's name
    ("foo quiet no-ia  # x", False, "youtube", "twitch:foo quiet no-ia no-youtube  # x"),  # other words are kept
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
    assert cfg.channels_file.read_text() == "twitch:foo no-youtube\ntwitch:bar no-upload no-ia\n"

    def set_upload(*words):
        twrec.cli.cmd_set_upload(SimpleNamespace(config=str(cfg.path), words=list(words)))

    set_upload("on", "bar")  # the master switch, as before there were several targets
    set_upload("youtube", "off", "bar")
    set_upload("IA", "on", "bar")
    assert cfg.channels_file.read_text() == "twitch:foo no-youtube\ntwitch:bar no-youtube\n"
    with pytest.raises(SystemExit):
        set_upload("twitter", "off", "bar")
    capsys.readouterr()
    twrec.cli.cmd_ls(SimpleNamespace(config=str(cfg.path)))
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "config.toml: upload on · IA on · YouTube on"
    assert out[3].split() == ["foo", "on", "on", "off", "IA"]
    assert out[4].split() == ["bar", "on", "on", "off", "IA"]


OLD_FORMAT = ("# my list\n\n  Foo  NO-IA no-upload # friend\nhttps://www.twitch.tv/Bar/ quiet\n"
              "https://live.douyin.com/123?x=1 no-youtube\ndouyin-456\ntwitch:baz\n!!! not a channel\nfoo\n")


def test_format_channels(tmp_path):
    path = tmp_path / "channels.txt"
    path.write_text(OLD_FORMAT)
    before = twrec.config.read_channel_opts(path)
    changes = twrec.config.format_channels(path)  # shows the changes only
    assert path.read_text() == OLD_FORMAT and not (tmp_path / "channels.txt.bak").exists()
    assert [n for n, _, _ in changes] == [3, 4, 5, 6, 9]
    assert twrec.config.format_channels(path, write=True) == changes
    assert path.read_text() == (
        "# my list\n\ntwitch:foo no-upload no-ia  # friend\ntwitch:bar quiet\n"
        "douyin:123 no-youtube\ndouyin:456\ntwitch:baz\n!!! not a channel\ntwitch:foo\n")
    assert (tmp_path / "channels.txt.bak").read_text() == OLD_FORMAT
    assert list(twrec.config.read_channel_opts(path).items()) == list(before.items())
    assert twrec.config.format_channels(path, write=True) == []  # already formatted


def test_channel_spec_round_trips():
    for login in ("foo_1", "douyin-555976133980"):
        spec = twrec.config.channel_spec(login)
        assert twrec.config.parse_login(spec) == login
    assert twrec.config.channel_spec("foo") == "twitch:foo"
    assert twrec.config.channel_spec("douyin-1") == "douyin:1"


def test_fmt_channels_command(make_cfg, capsys):
    cfg = make_cfg()
    cfg.channels_file.write_text("foo no-ia\ntwitch:bar\n")
    twrec.cli.cmd_fmt_channels(SimpleNamespace(config=str(cfg.path), write=False))
    assert "1 line(s) would change" in capsys.readouterr().out
    assert cfg.channels_file.read_text() == "foo no-ia\ntwitch:bar\n"
    twrec.cli.cmd_fmt_channels(SimpleNamespace(config=str(cfg.path), write=True))
    assert cfg.channels_file.read_text() == "twitch:foo no-ia\ntwitch:bar\n"
    twrec.cli.cmd_fmt_channels(SimpleNamespace(config=str(cfg.path), write=True))
    assert "nothing to change" in capsys.readouterr().out
