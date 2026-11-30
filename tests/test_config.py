"""Config validation."""

import pytest

import twrec.config


@pytest.mark.parametrize("key, ia", [
    ("identifier", 'identifier = "{typo}"'),
    ("filename", 'filename = "{typo}"'),
    ("title", 'title = "{typo}"'),
    ("subject", 'subject = ["ok", "{typo}"]'),
    ("extra_metadata.x", '[ia.extra_metadata]\nx = "{typo}"'),
    ("extra_metadata.x", '[ia.extra_metadata]\nx = ["ok", "{typo}"]'),
    ("title", 'title = "{login"'),
    ("title", 'title = "{}"'),
    ("title", 'title = "{login.typo}"'),
    ("title", 'title = "{date:%Y}"'),
    ("title", 'title = "{title[0]}"'),  # would fail for a stream without a title
])
def test_bad_templates_are_rejected(make_cfg, key, ia):
    with pytest.raises(SystemExit) as e:
        make_cfg(ia=ia)
    assert f"[ia] {key} = " in str(e.value)
    assert "{stream_id}" in str(e.value)  # lists the available variables


def test_valid_templates_are_accepted(make_cfg):
    make_cfg(ia='title = "{login} {name} {date} {stream_id} {title} {{literal}}"\n'
                '[ia.extra_metadata]\nyear = 2026\ntags = ["{login}", 1]')


def test_default_config_is_valid(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(twrec.config.DEFAULT_CONFIG, "utf-8")
    twrec.config.Config(path)
