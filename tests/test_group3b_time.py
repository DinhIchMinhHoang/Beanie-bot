"""Group 3b: channel_track / birthday / economy time fixes (real SQLiteStorage, mocked Discord)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytz

from core.storage import SQLiteStorage
from tests.test_audit_time_audio import (
    GID, Clock, _bot, _cfg, _guild, _m, _vchan, freeze_time_fn,
    make_birthday, make_channel_track,
)
import features.birthday as bd
import features.channel_track as ct

import pytest


@pytest.fixture
def storage(tmp_path):
    return SQLiteStorage(str(tmp_path))


def _interaction(guild_id=GID):
    i = MagicMock()
    i.guild_id = guild_id
    i.response.send_message = AsyncMock()
    i.response.defer = AsyncMock()
    i.followup.send = AsyncMock()
    i.user.guild_permissions.administrator = True
    return i


async def test_birthday_marker_not_set_when_send_fails_then_retried(storage, monkeypatch):
    storage.save_birthdays(GID, {"1": "10/03"})
    sent = []
    Clock(2026, 3, 10, 5, 0).install(monkeypatch, bd)
    f = make_birthday(storage, sent)
    f.bot.get_channel(900).send = AsyncMock(side_effect=RuntimeError("boom"))
    await f.birthday_check.coro(f)
    assert "last_birthday_post_date" not in storage.load_state(GID)
    f.bot.get_channel(900).send = AsyncMock(side_effect=lambda *a, **kw: sent.append(kw))
    await f.birthday_check.coro(f)
    assert len(sent) == 1


async def test_birthday_feb29_only_on_leap_day(storage, monkeypatch):
    storage.save_birthdays(GID, {"1": "29/02"})
    sent = []
    f = make_birthday(storage, sent)
    for y, m, d in ((2027, 2, 28), (2027, 3, 1), (2028, 2, 29)):
        Clock(y, m, d, 0, 5).install(monkeypatch, bd)
        await f.birthday_check.coro(f)
    assert len(sent) == 1


async def test_channel_remove_records_in_progress_time(storage, monkeypatch):
    Clock(2026, 6, 10, 12, 0).install(monkeypatch, ct)
    box = [10_000.0]
    freeze_time_fn(monkeypatch, ct, box)
    storage.add_tracked_channel(GID, 55)
    chan = _vchan(55, [_m(1)])
    bot = _bot(_guild())
    bot.get_channel = lambda cid: chan
    f = make_channel_track(storage, bot)
    f.channel_occupancy[55] = {"is_occupied": True, "occupy_start_time": 9_000.0}
    await ct.ChannelTrackingFeature.channel_remove.callback(f, _interaction(), "55")
    assert storage.load_channel_voice_stats(GID, 55, "2026-06") == pytest.approx(1000.0)


async def test_channel_edit_rejects_nan_inf(storage):
    storage.add_tracked_channel(GID, 55)
    f = make_channel_track(storage, _bot(_guild()))
    for bad in (float("nan"), float("inf"), -1.0):
        i = _interaction()
        await ct.ChannelTrackingFeature.channel_edit.callback(f, i, "55", bad)
        assert "❌" in i.followup.send.call_args[0][0]


async def test_channel_add_rejects_other_guild_channel(storage):
    chan = MagicMock(spec=discord.VoiceChannel)
    chan.guild = SimpleNamespace(id=GID + 1)
    bot = _bot(_guild())
    bot.get_channel = lambda cid: chan
    f = make_channel_track(storage, bot)
    await ct.ChannelTrackingFeature.channel_add.callback(f, _interaction(), "55")
    assert storage.load_tracked_channels(GID) == []


async def test_channel_list_caps_at_25_fields(storage):
    for cid in range(100, 130):
        storage.add_tracked_channel(GID, cid)
    f = make_channel_track(storage, _bot(_guild()))
    i = _interaction()
    await ct.ChannelTrackingFeature.channel_list.callback(f, i)
    assert len(i.followup.send.call_args.kwargs["embed"].fields) == 25
