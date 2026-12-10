"""Group 13: voice playback readiness helper + entry audio duration limit. No network / Discord."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import features.voice_track as vt
from features.voice_track import VoiceTrackingFeature


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(vt, "VOICE_SETTLE_DELAY", 0.01)
    monkeypatch.setattr(vt, "VOICE_TAIL_DELAY", 0.01)


def make_feature(clients=()):
    f = VoiceTrackingFeature.__new__(VoiceTrackingFeature)
    f.audio_lock = asyncio.Lock()
    f.ffmpeg_exec = "ffmpeg-x"
    f.bot = SimpleNamespace(voice_clients=list(clients))
    return f


class FakeConn:
    def __init__(self, version=1, ready_after=0):
        self.dave_protocol_version = version
        self._polls = 0
        self._ready_after = ready_after

    @property
    def can_encrypt(self):
        self._polls += 1
        return self._polls > self._ready_after


class FakeVC:
    def __init__(self, guild_id=1, channel_id=5, conn=None, events=None):
        self.guild = SimpleNamespace(id=guild_id)
        self.channel = SimpleNamespace(id=channel_id)
        self._connection = conn or FakeConn(ready_after=0)
        self.events = events if events is not None else []
        self.played = None
        self.disconnected = False

    def is_connected(self):
        return not self.disconnected

    def play(self, src):
        self.events.append("play")
        self.played = src

    def is_playing(self):
        return False

    async def disconnect(self):
        self.events.append("disconnect")
        self.disconnected = True

    async def move_to(self, ch):
        self.channel = ch


def chan(vc=None, guild_id=1, channel_id=5):
    c = MagicMock()
    c.id, c.guild = channel_id, SimpleNamespace(id=guild_id)
    c.connect = AsyncMock(return_value=vc)
    return c


def run(coro):
    return asyncio.run(coro)


def test_waits_for_dave_ready_plays_with_padding_and_cap(tmp_path, monkeypatch, caplog):
    p = tmp_path / "a.mp3"
    p.write_bytes(b"x" * 10)
    events = []
    vc = FakeVC(conn=FakeConn(ready_after=3), events=events)
    ff = MagicMock(side_effect=lambda *a, **k: "SRC")
    monkeypatch.setattr(vt.discord, "FFmpegPCMAudio", ff)
    f = make_feature()
    with caplog.at_level(logging.INFO):
        assert run(f._play_in_channel(chan(vc), str(p))) is True
    assert vc._connection._polls > 3  # polled until ready
    assert events == ["play", "disconnect"]
    assert vc.played == "SRC"
    assert ff.call_args.args[0] == str(p)
    assert ff.call_args.kwargs["executable"] == "ffmpeg-x"
    opts = ff.call_args.kwargs["options"]
    assert "adelay=200" in opts and "apad=pad_dur=0.25" in opts and " -t " not in opts
    line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("voice_play ")]
    assert len(line) == 1
    assert "guild=1 channel=5" in line[0] and "dave=1" in line[0] and "bytes=10" in line[0]
    assert "connect_ms=" in line[0] and "ready_ms=" in line[0] and "duration_ms=" in line[0]


def test_ready_wait_is_bounded(tmp_path, monkeypatch, caplog):
    p = tmp_path / "a.mp3"
    p.write_bytes(b"x")
    vc = FakeVC(conn=FakeConn(ready_after=10**9))
    monkeypatch.setattr(vt.discord, "FFmpegPCMAudio", MagicMock(return_value="S"))
    with caplog.at_level(logging.INFO):
        assert run(make_feature()._play_in_channel(chan(vc), str(p), max_wait=0.3)) is True
    assert vc.played == "S"
    assert any("not-ready" in r.getMessage() for r in caplog.records)


def test_settles_before_play_and_tail_before_disconnect(tmp_path, monkeypatch):
    p = tmp_path / "a.mp3"
    p.write_bytes(b"x")
    monkeypatch.setattr(vt, "VOICE_SETTLE_DELAY", 0.2)
    monkeypatch.setattr(vt, "VOICE_TAIL_DELAY", 0.2)
    stamps = {}
    vc = FakeVC(conn=FakeConn(version=0))
    vc.play = lambda s: stamps.setdefault("play", asyncio.get_event_loop().time())
    orig = vc.disconnect

    async def disc():
        stamps["disc"] = asyncio.get_event_loop().time()
        await orig()

    vc.disconnect = disc
    monkeypatch.setattr(vt.discord, "FFmpegPCMAudio", MagicMock())

    async def go():
        t0 = asyncio.get_event_loop().time()
        await make_feature()._play_in_channel(chan(vc), str(p))
        return t0

    t0 = run(go())
    assert stamps["play"] - t0 >= 0.19
    assert stamps["disc"] - stamps["play"] >= 0.19


def test_reuses_existing_client_without_connect(tmp_path, monkeypatch):
    p = tmp_path / "a.mp3"
    p.write_bytes(b"x")
    vc = FakeVC()
    c = chan(None)
    monkeypatch.setattr(vt.discord, "FFmpegPCMAudio", MagicMock())
    assert run(make_feature([vc])._play_in_channel(c, str(p))) is True
    c.connect.assert_not_awaited()
    assert vc.played is not None


def test_exception_disconnects_created_client_and_never_raises(tmp_path, monkeypatch, caplog):
    p = tmp_path / "a.mp3"
    p.write_bytes(b"x")
    vc = FakeVC()

    def boom(_):
        raise RuntimeError("opus broke")

    vc.play = boom
    monkeypatch.setattr(vt.discord, "FFmpegPCMAudio", MagicMock())
    with caplog.at_level(logging.ERROR):
        assert run(make_feature()._play_in_channel(chan(vc), str(p))) is False
    assert vc.disconnected
    assert any(r.exc_info for r in caplog.records)  # logging.exception


def test_source_error_callback_and_no_connect(tmp_path, monkeypatch):
    cb = MagicMock()
    c = chan(FakeVC())
    monkeypatch.setattr(vt.discord, "FFmpegPCMAudio", MagicMock(side_effect=RuntimeError("bad")))
    assert run(make_feature()._play_in_channel(c, "nope.mp3", on_source_error=cb)) is False
    cb.assert_called_once()
    c.connect.assert_not_awaited()


def test_say_consumer_and_entrance_use_helper(tmp_path, monkeypatch):
    f = make_feature()
    f.say_cooldowns = {}
    f._play_in_channel = AsyncMock(return_value=True)
    f.config = SimpleNamespace()
    monkeypatch.setattr(vt, "gTTS", lambda **k: SimpleNamespace(save=lambda path: open(path, "wb").write(b"x")))
    monkeypatch.setattr(vt.GuildConfig, "get_temp_tts_path", staticmethod(lambda n: str(tmp_path / f"{n}.mp3")))
    f.say_queue = asyncio.Queue()
    ch = MagicMock()
    iv = MagicMock()
    iv.id = 7
    iv.user.voice.channel = ch
    iv.followup.send = AsyncMock()

    async def go():
        await f.say_queue.put((iv, "hi"))
        t = asyncio.create_task(f.process_say_queue())
        for _ in range(100):
            if f._play_in_channel.await_count:
                break
            await asyncio.sleep(0.02)
        t.cancel()
        member = SimpleNamespace(id=9, display_name="B", guild=SimpleNamespace(id=1))
        await f.play_entrance_sound(member, ch, "Diamond", {"type": "default"})

    run(go())
    assert f._play_in_channel.await_count == 2
    assert all(c.args[0] is ch for c in f._play_in_channel.await_args_list)


# --- _validate_audio ---

def test_validate_never_probes_duration_any_length_accepted(monkeypatch, tmp_path):
    p = tmp_path / "e.mp3"
    p.write_bytes(b"ID3" + b"\0" * 50)

    def boom(*a, **k):
        raise AssertionError("subprocess/ffprobe must not be used")

    monkeypatch.setattr(vt.shutil, "which", lambda n: None)
    monkeypatch.setattr(vt.subprocess, "run", boom)
    assert vt._validate_audio(str(p), ".mp3", 200 * 1024) is None


def test_playback_options_have_no_duration_cap():
    assert " -t " not in vt.VOICE_FFMPEG_OPTIONS and not hasattr(vt, "MAX_ENTRY_SECONDS")


def test_long_playback_not_cut_by_ready_max_wait(tmp_path, monkeypatch):
    p = tmp_path / "a.mp3"
    p.write_bytes(b"x")
    vc = FakeVC(conn=FakeConn(version=0))
    n = {"i": 0}

    def playing():
        n["i"] += 1
        return n["i"] < 30 and not vc.disconnected  # ~3 s of playback, longer than max_wait

    vc.is_playing = playing
    monkeypatch.setattr(vt.discord, "FFmpegPCMAudio", MagicMock())
    assert run(make_feature()._play_in_channel(chan(vc), str(p), max_wait=0.3)) is True
    assert n["i"] >= 30
