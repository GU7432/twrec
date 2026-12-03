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


@pytest.mark.parametrize("before, on, target, after", [
    ("foo", False, "youtube", "foo no-youtube"),
    ("foo no-youtube", True, "youtube", "foo"),
    ("foo no-youtube", False, "ia", "foo no-upload"),  # every target off
    ("foo no-upload", True, "youtube", "foo no-ia"),  # only that one on
    ("foo no-upload", False, "youtube", "foo no-upload"),
    ("foo no-ia", True, None, "foo"),
    ("foo no-ia", False, None, "foo no-upload"),
    ("foo quiet no-ia  # x", False, "youtube", "foo quiet no-upload  # x"),  # other words are kept
])
def test_set_upload_per_target(tmp_path, before, on, target, after):
    path = tmp_path / "channels.txt"
    path.write_text(before + "\n")
    changed = twrec.config.set_channel_upload(path, {"foo"}, on, target)
    assert path.read_text() == after + "\n"
    assert changed == ([] if before == after else ["foo"])


def test_channel_targets(make_cfg):
    cfg = make_cfg(ia="[youtube]\nenabled = true")
    cfg.channels_file.write_text("a\nb no-youtube\nc no-upload\nd no-ia\n")
    assert [cfg.channel_targets(l) for l in "abcde"] == [
        ["ia", "youtube"], ["ia"], [], ["youtube"], ["ia", "youtube"]]
    assert make_cfg().targets == ["ia"]  # YouTube is off unless enabled


def test_ls_and_add_per_target(make_cfg, capsys):
    cfg = make_cfg(ia="[youtube]\nenabled = true")
    cfg.channels_file.write_text("")
    twrec.cli.cmd_add(SimpleNamespace(config=str(cfg.path), channels=["foo"], no_upload=True, target=["youtube"]))
    twrec.cli.cmd_add(SimpleNamespace(config=str(cfg.path), channels=["bar"], no_upload=True, target=None))
    assert cfg.channels_file.read_text() == "foo no-youtube\nbar no-upload\n"
    capsys.readouterr()
    twrec.cli.cmd_ls(SimpleNamespace(config=str(cfg.path)))
    assert capsys.readouterr().out == "foo  (no YouTube)\nbar  (no upload)\n"
