"""channels.txt parsing and editing."""

from types import SimpleNamespace

import pytest

import twrec.cli
import twrec.config


@pytest.mark.parametrize("line, expected", [
    ("foo", ("foo", True)),
    ("  Foo  # comment", ("foo", True)),
    ("https://www.twitch.tv/Foo_1/", ("foo_1", True)),
    ("foo no-upload", ("foo", False)),
    ("foo NO-UPLOAD # comment", ("foo", False)),
    ("foo # no-upload", ("foo", True)),
    ("", None),
    ("# foo", None),
])
def test_parse_channel_line(line, expected):
    assert twrec.config.parse_channel_line(line) == expected


def test_first_line_wins_and_order_is_kept(tmp_path):
    path = tmp_path / "channels.txt"
    path.write_text("b no-upload\na\nB\n")
    assert list(twrec.config.read_channel_opts(path).items()) == [("b", False), ("a", True)]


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
    assert twrec.config.read_channel_opts(path) == {"foo": True, "bar": False}
    assert "# friend" in path.read_text()


def test_add_and_rm_commands(make_cfg):
    cfg = make_cfg()
    cfg.channels_file.write_text("# keep\nfoo")  # no trailing newline
    args = SimpleNamespace(config=str(cfg.path), channels=["FOO", "twitch.tv/Bar", "bar"], no_upload=True)
    twrec.cli.cmd_add(args)
    assert cfg.channels_file.read_text() == "# keep\nfoo\nbar no-upload\n"
    twrec.cli.cmd_rm(SimpleNamespace(config=str(cfg.path), channels=["foo"]))
    assert cfg.channels_file.read_text() == "# keep\nbar no-upload\n"


def test_unlisted_channels_default_to_upload_on(make_cfg):
    cfg = make_cfg()
    cfg.channels_file.write_text("foo no-upload\n")
    assert not cfg.upload_on("foo")
    assert cfg.upload_on("someone_else")
