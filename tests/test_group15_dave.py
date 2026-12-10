"""Group 15: DAVE readiness recovery, voice debug log, ack diagnostics, davey pin. No network / Discord."""
import asyncio
import logging
import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands

import core.logging_setup as ls
import features.voice_track as vt
from features.voice_track import VoiceTrackingFeature

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(vt, "VOICE_SETTLE_DELAY", 0.0)
    monkeypatch.setattr(vt, "VOICE_TAIL_DELAY", 0.0)
    monkeypatch.setattr(vt, "VOICE_POLL_INTERVAL", 0.005)
    monkeypatch.setattr(vt.discord, "FFmpegPCMAudio", MagicMock(return_value="SRC"))


class Conn:
    def __init__(self, version=1, ready=False, session=True):
        self.dave_protocol_version = version
        self.can_encrypt = ready
        self.dave_session = SimpleNamespace(ready=ready) if session else None
        self.dave_pending_transitions = {5: 1}
        self.dave_downgraded = False
        self.ws = SimpleNamespace(socket=SimpleNamespace(closed=False))


class VC:
    def __init__(self, conn, events):
        self._connection, self.events = conn, events
        self.guild = SimpleNamespace(id=1)
        self.channel = SimpleNamespace(id=5)
        self.disconnected = False

    def is_connected(self):
        return not self.disconnected

    def play(self, src):
        self.events.append("play")

    def is_playing(self):
        return False

    async def disconnect(self):
        self.events.append("disconnect")
        self.disconnected = True


def feature():
    f = VoiceTrackingFeature.__new__(VoiceTrackingFeature)
    f.ffmpeg_exec = "ff"
    f.bot = SimpleNamespace(voice_clients=[])
    return f


def channel(clients):
    c = MagicMock()
    c.id, c.guild = 5, SimpleNamespace(id=1)
    c.connect = AsyncMock(side_effect=list(clients))
    return c


def audio(tmp_path):
    p = tmp_path / "a.mp3"
    p.write_bytes(b"x")
    return str(p)


def test_timing_constants_and_flags(monkeypatch):
    monkeypatch.undo()  # drop the autouse speed-ups: assert the real values
    assert vt.VOICE_READY_MAX_WAIT == 5.0 and vt.VOICE_POLL_INTERVAL == 0.05
    assert vt.VOICE_SETTLE_DELAY == 0.15 and vt.VOICE_TAIL_DELAY == 0.25
    assert "adelay=200" in vt.VOICE_FFMPEG_OPTIONS and "apad=pad_dur=0.25" in vt.VOICE_FFMPEG_OPTIONS


def test_not_ready_then_one_reconnect_then_ready(tmp_path, caplog):
    ev = []
    vc1, vc2 = VC(Conn(ready=False), ev), VC(Conn(ready=True), ev)
    ch = channel([vc1, vc2])
    with caplog.at_level(logging.INFO):
        assert asyncio.run(feature()._play_in_channel(ch, audio(tmp_path), max_wait=0.05)) is True
    assert ev == ["disconnect", "play", "disconnect"]  # recovery disconnect, play on fresh client, final disconnect
    assert ch.connect.await_count == 2
    line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("voice_play ")][0]
    assert "attempts=2" in line and "total_ms=" in line and "(not-ready)" not in line
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_never_ready_warns_with_diagnostic_still_plays_bounded(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(vt, "_davey_version", lambda: "9.9.9")
    ev = []
    ch = channel([VC(Conn(ready=False), ev), VC(Conn(ready=False), ev)])
    with caplog.at_level(logging.INFO):
        assert asyncio.run(asyncio.wait_for(feature()._play_in_channel(ch, audio(tmp_path), max_wait=0.05), 5)) is True
    assert ch.connect.await_count == 2  # exactly one recovery, never more
    assert "play" in ev
    warn = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warn) == 1
    for part in ("version=1", "session=True", "session_ready=False", "pending_transitions=1",
                 "downgraded=False", "ws_open=True", "davey=9.9.9"):
        assert part in warn[0]
    line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("voice_play ")][0]
    assert "dave=1(not-ready)" in line and "attempts=2" in line


def test_no_dave_skips_wait(tmp_path, monkeypatch):
    slept = []
    real = asyncio.sleep

    async def spy(t, *a):
        slept.append(t)
        await real(0)

    monkeypatch.setattr(vt.asyncio, "sleep", spy)
    ev = []
    ch = channel([VC(Conn(version=0, ready=False, session=False), ev)])
    assert asyncio.run(feature()._play_in_channel(ch, audio(tmp_path))) is True
    assert ch.connect.await_count == 1
    assert vt.VOICE_POLL_INTERVAL not in slept  # no readiness polling at all


def test_voice_debug_handler_only_voice_loggers(tmp_path, monkeypatch):
    monkeypatch.delenv("VOICE_DEBUG", raising=False)
    log_dir = Path(ls.setup_logging(str(tmp_path), secrets=[], console=False))
    try:
        logging.getLogger("discord.voice_state").debug("dave-state-line")
        logging.getLogger("discord.voice_client").debug("vclient-line")
        logging.getLogger("discord.gateway").debug("Voice websocket frame received: %s",
                                                   "{'secret_key': [1, 2, 3], 'token': 'abcd1234'}")
        logging.getLogger("discord.gateway").debug("For Shard ID %s: WebSocket Event: %s", 0, "message content")
        logging.getLogger("other").debug("other-debug")
        logging.getLogger("discord.voice_state").info("voice-info")
    finally:
        ls.shutdown_logging()
    vd = (log_dir / "voice_debug.log").read_text(encoding="utf-8")
    beanie = (log_dir / "beanie.log").read_text(encoding="utf-8")
    assert "dave-state-line" in vd and "vclient-line" in vd and "Voice websocket frame received" in vd
    assert "[1, 2, 3]" not in vd and "abcd1234" not in vd
    assert "WebSocket Event" not in vd and "other-debug" not in vd
    for text in ("dave-state-line", "vclient-line", "Voice websocket frame", "WebSocket Event", "other-debug"):
        assert text not in beanie  # DEBUG never reaches beanie.log
    assert "voice-info" in beanie
    assert logging.getLogger("discord.voice_state").level == logging.NOTSET  # restored on shutdown


def test_voice_debug_off(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICE_DEBUG", "0")
    log_dir = Path(ls.setup_logging(str(tmp_path), secrets=[], console=False))
    ls.shutdown_logging()
    assert not (log_dir / "voice_debug.log").exists()


def _iv(age_ms, extras=None):
    i = MagicMock()
    i.created_at = discord.utils.utcnow() - timedelta(milliseconds=age_ms)
    i.command = SimpleNamespace(qualified_name="entry upload")
    i.guild_id, i.user.id = 11, 22
    i.extras = {} if extras is None else extras
    return i


@pytest.mark.asyncio
async def test_ack_timeout_logs_start_age(caplog):
    import main
    tree = main.BeanieTree.__new__(main.BeanieTree)
    iv = _iv(100)
    assert await tree.interaction_check(iv) is True
    assert 90 <= iv.extras["start_age_ms"] < 1500
    iv.created_at = discord.utils.utcnow() - timedelta(milliseconds=3900)
    nf = discord.NotFound(SimpleNamespace(status=404, reason="x"), {"code": 10062, "message": "Unknown interaction"})
    with caplog.at_level(logging.WARNING):
        await tree.on_error(iv, app_commands.CommandInvokeError(SimpleNamespace(name="u"), nf))
    msg = [r.getMessage() for r in caplog.records if "ack_timeout" in r.getMessage()][0]
    assert re.search(r"age_ms=39\d\d start_age_ms=\d+$", msg)


def test_requirements_pin_davey_exact():
    lines = [ln.strip() for ln in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()]
    pins = [ln for ln in lines if re.match(r"^davey\s*(==|>=|<=|~=|<|>)", ln)]
    assert len(pins) == 1 and re.fullmatch(r"davey==\d+\.\d+\.\d+", pins[0])
    # discord.py 2.7.1 never calls prepare_transition, which davey>=0.2.0 needs
    assert tuple(map(int, pins[0].split("==")[1].split("."))) < (0, 2, 0)
