"""Group 4: safe, per-guild audio paths and upload validation."""
import os
from pathlib import Path

import pytest

import features.voice_track as vt
from core.guild_config import GuildConfig


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setenv("BEANIE_BASE_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path.parent)
    return tmp_path


def test_paths_anchored_at_base_and_per_guild(base):
    a = GuildConfig.get_user_sfx_path(1, 42, ".ogg")
    b = GuildConfig.get_user_sfx_path(2, 42, ".ogg")
    assert a == str(base / "data" / "sfx" / "1" / "custom_42.ogg") and a != b


def test_temp_paths_unique_in_tmp(base):
    p1, p2 = GuildConfig.get_temp_tts_path("tts_1"), GuildConfig.get_temp_tts_path("tts_1")
    assert p1 != p2 and Path(p1).parent == base / "data" / "sfx" / "tmp"


def _write(p, data):
    p.write_bytes(data)
    return str(p)


@pytest.mark.parametrize("data,ext,ok", [
    (b"ID3\x03\x00xx", ".mp3", True),
    (b"\xff\xfbxx", ".mp3", True),
    (b"OggSxx", ".ogg", True),
    (b"MZ\x90\x00", ".mp3", False),
    (b"OggSxx", ".mp3", False),
    (b"", ".mp3", False),
])
def test_validate_magic_and_empty(tmp_path, monkeypatch, data, ext, ok):
    monkeypatch.setattr(vt.shutil, "which", lambda _: None)
    err = vt._validate_audio(_write(tmp_path / "f", data), ext, 1024)
    assert (err is None) == ok


def test_validate_size_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(vt.shutil, "which", lambda _: None)
    assert vt._validate_audio(_write(tmp_path / "f", b"ID3" + b"x" * 100), ".mp3", 50)


def test_install_replaces_and_drops_other_ext(base):
    old = Path(GuildConfig.get_user_sfx_path(1, 42, ".ogg"))
    old.parent.mkdir(parents=True)
    old.write_bytes(b"OggSold")
    stage = vt._stage_path(1, 42, ".mp3")
    Path(stage).write_bytes(b"ID3new")
    vt._install_custom(stage, 1, 42, ".mp3")
    assert not old.exists() and not os.path.exists(stage)
    assert Path(GuildConfig.get_user_sfx_path(1, 42, ".mp3")).read_bytes() == b"ID3new"
