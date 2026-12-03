import os
import subprocess
import sys
from pathlib import Path

import pytest

from parser.channels import ChannelConfigError, append_channel, load_channels, normalize_username
from parser.settings import DOOR_ROOT, load_settings

SOLID_ADD = DOOR_ROOT.parent


def test_default_data_dir_is_next_to_the_door(monkeypatch):
    monkeypatch.delenv("DOOR1_DATA_DIR", raising=False)
    s = load_settings()
    assert s.data_dir == (SOLID_ADD / "main_yadro" / "door1_data").resolve()
    assert s.db_url == f"sqlite:///{s.data_dir / 'door1.db'}"


@pytest.mark.parametrize("cwd", [SOLID_ADD, DOOR_ROOT, Path("/")])
def test_data_dir_does_not_depend_on_cwd(cwd):
    env = {k: v for k, v in os.environ.items() if k != "DOOR1_DATA_DIR"}
    out = subprocess.run(
        [sys.executable, "-c", "from parser.settings import load_settings; print(load_settings().data_dir)"],
        cwd=cwd, env=env, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert out == str((SOLID_ADD / "main_yadro" / "door1_data").resolve())


def test_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("DOOR1_DATA_DIR", str(tmp_path / "elsewhere"))
    assert load_settings().data_dir == tmp_path / "elsewhere"
    monkeypatch.setenv("DOOR1_DATA_DIR", "../main_yadro/door1_data")
    assert load_settings().data_dir == (SOLID_ADD / "main_yadro" / "door1_data").resolve()


@pytest.mark.parametrize(
    "raw", ["kunuz", "@Kunuz", "https://t.me/kunuz", "t.me/s/kunuz", "https://t.me/kunuz/101758", "telegram.me/kunuz"]
)
def test_normalize_username(raw):
    assert normalize_username(raw) == "kunuz"


@pytest.mark.parametrize("raw", ["https://t.me/+AbCdEf", "t.me/joinchat/AAAA", "ab", "1channel", "bad-name"])
def test_normalize_username_rejects(raw):
    with pytest.raises(ChannelConfigError):
        normalize_username(raw)


def test_channels_yaml_roundtrip(tmp_path):
    path = tmp_path / "channels.yaml"
    path.write_text("# watch list\nchannels:\n  - username: kunuz\n    category: news\n  - Daryo\n")
    assert [(c.username, c.category) for c in load_channels(path)] == [("kunuz", "news"), ("daryo", None)]
    assert append_channel(path, "uzumbank", "finance") is True
    assert append_channel(path, "kunuz", None) is False
    text = path.read_text()
    assert text.startswith("# watch list")
    assert [c.username for c in load_channels(path)] == ["kunuz", "daryo", "uzumbank"]


def test_shipped_channels_yaml_is_valid():
    chans = load_channels(DOOR_ROOT / "config" / "channels.yaml")
    assert len(chans) >= 20
    assert len({c.username for c in chans}) == len(chans)
