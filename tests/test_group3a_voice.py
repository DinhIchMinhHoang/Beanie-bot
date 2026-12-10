"""Group 3a (voice): phantom hours, AFK/bot policy, restart resync, role sync, /rank list, locks, cooldowns."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
import pytz

import features.voice_track as vt
from core.storage import SQLiteStorage
from features.voice_track import VoiceTrackingFeature, add_competitor

GID = 1000
VN = pytz.timezone("Asia/Ho_Chi_Minh")


@pytest.fixture
def storage(tmp_path):
    return SQLiteStorage(str(tmp_path))


def _member(uid, bot=False, voice_channel=None):
    m = MagicMock()
    m.id = uid
    m.bot = bot
    m.guild.id = GID
    m.guild.afk_channel = None
    m.voice = SimpleNamespace(channel=voice_channel) if voice_channel else None
    return m


def _chan(cid, members=()):
    c = MagicMock(spec=discord.VoiceChannel)
    c.id = cid
    c.members = list(members)
    return c


def _guild(members=(), afk=None, channels=()):
    g = MagicMock()
    g.id = GID
    g.afk_channel = afk
    g.get_member = lambda i: next((m for m in members if m.id == i), None)
    g.voice_channels = list(channels)
    return g


def make_voice(storage, guild=None):
    bot = MagicMock()
    bot.guilds = [guild] if guild else []
    bot.get_guild = lambda i: guild
    bot.wait_until_ready = AsyncMock()
    off = MagicMock(start=MagicMock(), cancel=MagicMock())
    gcfg = MagicMock()
    gcfg.get_rank_role_ids.return_value = []
    cfg = SimpleNamespace(get_storage=lambda: storage, VIETNAM_TZ=VN, get_guild_config=lambda gid: gcfg)
    with patch.multiple(VoiceTrackingFeature, update_leaderboard=off, monthly_reset_check=off,
                        periodic_role_sync=off, voice_checkpoint=off):
        with patch("asyncio.create_task", side_effect=lambda c, *a, **k: (c.close(), MagicMock())[1]):
            return VoiceTrackingFeature(bot, "ffmpeg", cfg)


def _freeze(monkeypatch, box):
    monkeypatch.setattr(vt, "time", SimpleNamespace(time=lambda: box[0]))


def _ev(ch):
    return SimpleNamespace(channel=ch)


async def test_removed_competitor_stops_accruing(storage, monkeypatch):
    box = [1000.0]
    _freeze(monkeypatch, box)
    storage.save_competitors(GID, {"7": "c"})
    ch = _chan(5)
    m = _member(7, voice_channel=ch)
    f = make_voice(storage, _guild([m]))
    await f.on_voice_state_update(m, _ev(None), _ev(ch))
    storage.save_competitors(GID, {})
    box[0] = 2000.0
    await f.on_voice_state_update(m, _ev(ch), _ev(None))  # early-return path must pop the join time
    assert f.voice_join_times[GID] == {}
    box[0] = 3000.0
    f.checkpoint_voice_stats(GID)
    assert storage.load_voice_stats(GID).get("7", 0) == 0


async def test_checkpoint_skips_user_no_longer_in_voice(storage, monkeypatch):
    box = [1000.0]
    _freeze(monkeypatch, box)
    storage.save_competitors(GID, {"7": "c"})
    m = _member(7, voice_channel=None)  # not in voice any more
    f = make_voice(storage, _guild([m]))
    f.voice_join_times[GID] = {"7": 0.0}
    f.checkpoint_voice_stats(GID)
    assert storage.load_voice_stats(GID).get("7", 0) == 0
    assert f.voice_join_times[GID] == {}


async def test_afk_channel_not_counted_and_move_in_out(storage, monkeypatch):
    box = [1000.0]
    _freeze(monkeypatch, box)
    storage.save_competitors(GID, {"7": "c"})
    afk, ch = _chan(9), _chan(5)
    m = _member(7)
    m.guild.afk_channel = afk
    f = make_voice(storage, _guild([m], afk=afk))
    await f.on_voice_state_update(m, _ev(None), _ev(afk))
    assert f.voice_join_times.get(GID, {}) == {}
    await f.on_voice_state_update(m, _ev(afk), _ev(ch))  # AFK -> normal starts counting
    assert "7" in f.voice_join_times[GID]
    box[0] = 1600.0
    await f.on_voice_state_update(m, _ev(ch), _ev(afk))  # normal -> AFK stops and credits
    assert storage.load_voice_stats(GID)["7"] == pytest.approx(600.0)


async def test_bot_never_tracked_and_cannot_be_added(storage, monkeypatch):
    box = [1000.0]
    _freeze(monkeypatch, box)
    storage.save_competitors(GID, {"8": "c"})
    b = _member(8, bot=True)
    f = make_voice(storage, _guild([b]))
    await f.on_voice_state_update(b, _ev(None), _ev(_chan(5)))
    assert f.voice_join_times.get(GID, {}) == {}
    ok, msg = await add_competitor(f, MagicMock(id=GID), b, f.config)
    assert not ok and "Bot" in msg


async def test_restart_resync_credits_capped_and_reseeds(storage, monkeypatch):
    box = [1000.0]
    _freeze(monkeypatch, box)
    storage.save_competitors(GID, {"7": "c", "8": "c"})
    storage.save_state(GID, {"voice_active": {"7": 100.0}})  # checkpoint far in the past
    ch = _chan(5)
    m7, m8 = _member(7, voice_channel=ch), _member(8, voice_channel=ch)
    ch.members = [m7, m8]
    f = make_voice(storage, _guild([m7, m8], channels=[ch]))
    box[0] = 100000.0
    await f.on_ready()
    assert storage.load_voice_stats(GID)["7"] == pytest.approx(vt.MAX_RESTART_CREDIT)
    assert f.voice_join_times[GID] == {"7": 100000.0, "8": 100000.0}
    assert storage.load_state(GID)["voice_active"] == {"7": 100000.0, "8": 100000.0}


async def test_role_sync_keeps_old_roles_when_add_fails_and_none_role_ids(storage):
    f = make_voice(storage)
    storage.save_competitors(GID, {"7": "c"})
    storage.save_voice_stats(GID, {"7": 0.0})
    old = MagicMock(id=11)
    new = MagicMock(id=10)
    m = MagicMock(id=7)
    m.roles = [old]
    m.add_roles = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "no"))
    m.remove_roles = AsyncMock()
    guild = MagicMock(id=GID)
    guild.members = [m]
    guild.get_role = lambda rid: new if rid == 10 else old
    gcfg = MagicMock()
    gcfg.get_rank_role_ids.return_value = [10, 11]
    f.config.get_guild_config = lambda gid: gcfg
    await f.apply_rank_roles_to_guild(guild)
    m.remove_roles.assert_not_called()
    gcfg.get_rank_role_ids.return_value = None  # must not raise TypeError
    guild.members = []
    await f.apply_rank_roles_to_guild(guild)


async def test_rank_list_splits_long_output(storage):
    f = make_voice(storage)
    comps = {str(i): "c" for i in range(1, 121)}
    storage.save_competitors(GID, comps)
    storage.save_voice_stats(GID, {k: 3600.0 for k in comps})
    inter = MagicMock()
    inter.guild = _guild()
    inter.guild.id = GID
    inter.response.defer = AsyncMock()
    inter.followup.send = AsyncMock()
    await f.rank_cmd.callback(f, inter, action="list")
    sent = [c.args[0] for c in inter.followup.send.call_args_list]
    assert len(sent) > 1 and all(len(s) <= 1900 for s in sent)
    assert sum(s.count("**") // 2 for s in sent) >= 120


async def test_leaderboard_in_progress_lock_not_released_by_other_run(storage, monkeypatch):
    g = _guild()
    f = make_voice(storage, g)
    f.bot.guilds = [g]
    _freeze(monkeypatch, [1000.0])
    f.leaderboard_updating.add(GID)
    f.leaderboard_update_times[GID] = 1000.0
    await VoiceTrackingFeature.update_leaderboard.coro(f)
    assert GID in f.leaderboard_updating


async def test_say_cooldown_keyed_by_guild_and_pruned(storage):
    f = make_voice(storage)
    f.say_cooldowns = {(1, i): 0.0 for i in range(1001)}
    storage.save_voice_stats(GID, {"7": 100 * 3600.0})
    inter = MagicMock()
    inter.guild.id = GID
    inter.user.id = 7
    inter.user.voice.channel = MagicMock()
    inter.response.defer = AsyncMock()
    inter.followup.send = AsyncMock()
    await f.say_cmd.callback(f, inter, "hi")
    assert (GID, "7") in f.say_cooldowns and len(f.say_cooldowns) <= 2
