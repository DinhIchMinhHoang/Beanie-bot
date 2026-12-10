"""Audit probes (time/reset/restart/audio). Tests assert CORRECT behavior; a failing test = bug confirmed.

Real SQLiteStorage on tmp_path; Discord/gTTS/ffmpeg mocked. Time frozen by patching the module-level
`datetime` / `time` of the module under test. "Restart" = new feature instance over the same DB.
"""
import asyncio
import os
import sqlite3
import textwrap
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
import pytz

import features.birthday as bd
import features.channel_track as ct
import features.economy as eco
import features.voice_track as vt
from core.storage import SQLiteStorage
from features.birthday import BirthdayFeature
from features.channel_track import ChannelTrackingFeature
from features.economy import EconomyFeature
from features.voice_track import EntryCommandsGroup, EntryTTSModal, VoiceTrackingFeature

ROOT = Path(__file__).resolve().parent.parent
GID = 1000
VN = pytz.timezone("Asia/Ho_Chi_Minh")
IMMORTAL_SECS = 140 * 3600.0


# ------------------------------------------------------------------ helpers

class Clock:
    """Frozen instant; install() makes module.datetime.now() return it."""

    def __init__(self, y, m, d, h=0, mi=0, tz=VN):
        self.t = tz.localize(datetime(y, m, d, h, mi)).astimezone(pytz.utc)

    def install(self, monkeypatch, module):
        clock = self

        class FakeDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.t.astimezone(tz) if tz else clock.t.astimezone(VN).replace(tzinfo=None)

        monkeypatch.setattr(module, "datetime", FakeDT)
        return self


def freeze_time_fn(monkeypatch, module, box):
    """module.time.time() -> box[0]."""
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: box[0]))


@pytest.fixture
def storage(tmp_path):
    return SQLiteStorage(str(tmp_path))


def _guild():
    g = MagicMock()
    g.id = GID
    g.get_member = lambda i: None
    return g


def _gcfg():
    g = MagicMock()
    g.get_general_channel_id.return_value = None
    g.get_rank_role_ids.return_value = []
    g.get_rank_category_id.return_value = None
    g.get_birthday_channel_ids.return_value = [900]
    g.get_patch_notes_channel_id.return_value = 777
    return g


def _cfg(storage):
    g = _gcfg()
    return SimpleNamespace(
        get_storage=lambda: storage, VIETNAM_TZ=VN, get_guild_config=lambda gid: g,
        BIRTHDAY_WISHES=["Happy birthday {name}!"],
    )


def _bot(*guilds):
    b = MagicMock()
    b.guilds = list(guilds)
    b.voice_clients = []
    b.wait_until_ready = AsyncMock()
    b.get_channel = MagicMock(return_value=None)
    return b


def make_voice(storage, bot=None):
    """New VoiceTrackingFeature (empty RAM) over storage; loops not started."""
    bot = bot or _bot(_guild())
    off = MagicMock(start=MagicMock(), cancel=MagicMock())
    with patch.multiple(VoiceTrackingFeature, update_leaderboard=off, monthly_reset_check=off,
                        periodic_role_sync=off, voice_checkpoint=off):
        with patch("asyncio.create_task", side_effect=lambda c, *a, **k: (c.close(), MagicMock())[1]):
            f = VoiceTrackingFeature(bot, "ffmpeg", _cfg(storage))
    f.apply_rank_roles_to_guild = AsyncMock()
    f.update_leaderboard = AsyncMock()
    return f


def seed_stats(storage, stats, gid=GID):
    storage.save_voice_stats(gid, stats)
    storage.save_competitors(gid, {k: "c" for k in stats})


def archive(storage, y, m):
    return storage.load_voice_stats_archive(GID, y, m)


# ------------------------------------------------------- voice monthly reset

OLD = {"1": 7200.0, "2": 3600.0}


async def test_T1_monthly_reset_normal(storage, monkeypatch):
    # T1: marker=5, now June 1 VN -> archive 2026-05 has old stats, live zeroed, marker=6
    Clock(2026, 6, 1, 0, 10).install(monkeypatch, vt)
    seed_stats(storage, OLD)
    storage.save_state(GID, {"last_reset_month": 5})
    f = make_voice(storage)
    await f.monthly_reset_check.coro(f)
    assert archive(storage, 2026, 5) == OLD
    assert storage.load_voice_stats(GID) == {"1": 0.0, "2": 0.0}
    assert storage.load_state(GID)["last_reset_month"] == 6


async def test_T2_crash_between_zeroing_and_marker_does_not_overwrite_archive(storage, monkeypatch):
    # T2: save_state fails once after live stats zeroed; on restart the 2026-05 archive must keep old stats
    Clock(2026, 6, 1, 0, 10).install(monkeypatch, vt)
    seed_stats(storage, OLD)
    storage.save_state(GID, {"last_reset_month": 5})
    real = storage.save_state
    calls = []

    def flaky(gid, data):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("crash before marker save")
        return real(gid, data)

    monkeypatch.setattr(storage, "save_state", flaky)
    f1 = make_voice(storage)
    await f1.monthly_reset_check.coro(f1)
    f2 = make_voice(storage)  # restart
    await f2.monthly_reset_check.coro(f2)
    assert archive(storage, 2026, 5) == OLD, "archive overwritten by zeroed stats after crash+restart"


async def test_T3_january_rollover(storage, monkeypatch):
    # T3: marker=12, now Jan 1 2027 -> archive key (2026,12)
    Clock(2027, 1, 1, 0, 10).install(monkeypatch, vt)
    seed_stats(storage, OLD)
    storage.save_state(GID, {"last_reset_month": 12})
    f = make_voice(storage)
    await f.monthly_reset_check.coro(f)
    assert archive(storage, 2026, 12) == OLD
    assert storage.load_state(GID)["last_reset_month"] == 1


async def test_T4_marker_equals_month_after_12_months_down(storage, monkeypatch):
    # T4: bot down exactly 12 months: marker=6, now June 2027, stats non-empty -> reset must still occur
    Clock(2027, 6, 5, 12, 0).install(monkeypatch, vt)
    seed_stats(storage, OLD)
    storage.save_state(GID, {"last_reset_month": 6, "last_reset_year": 2026})  # marker carries its year
    f = make_voice(storage)
    await f.monthly_reset_check.coro(f)
    assert storage.load_voice_stats(GID) == {"1": 0.0, "2": 0.0}, "month-only marker skipped reset after 12 months"


async def test_T5_downtime_two_months_archive_period_sane(storage, monkeypatch):
    # T5: marker=1 (stats accumulated in January), bot back in March.
    # Expectation: the data belongs to January, so it must NOT be filed under 2026-02 (that would claim
    # January's hours as February's); it should be archived under (2026,1) (marker month).
    Clock(2026, 3, 2, 12, 0).install(monkeypatch, vt)
    seed_stats(storage, OLD)
    storage.save_state(GID, {"last_reset_month": 1})
    f = make_voice(storage)
    await f.monthly_reset_check.coro(f)
    assert archive(storage, 2026, 1) == OLD, f"Jan data mislabeled; feb archive={archive(storage, 2026, 2)}"


async def test_T6_fresh_db_no_marker_keeps_stats_and_sets_marker(storage, monkeypatch):
    # T6: no marker -> stats intact, marker recorded
    Clock(2026, 6, 15, 12, 0).install(monkeypatch, vt)
    seed_stats(storage, OLD)
    f = make_voice(storage)
    await f.monthly_reset_check.coro(f)
    assert storage.load_voice_stats(GID) == OLD
    assert storage.load_state(GID).get("last_reset_month") == 6


async def test_T7_clear_purchases_after_marker_save_failure_eventually_clears(storage, monkeypatch):
    # T7: clear_purchases fails once after marker saved; after restart purchases must eventually clear
    Clock(2026, 6, 1, 0, 10).install(monkeypatch, vt)
    seed_stats(storage, OLD)
    storage.save_state(GID, {"last_reset_month": 5})
    storage.add_purchase(GID, 1, "2026-05", "hours", 5.0)
    real = storage.clear_purchases
    n = []

    def flaky(gid):
        n.append(1)
        if len(n) == 1:
            raise RuntimeError("db hiccup")
        return real(gid)

    monkeypatch.setattr(storage, "clear_purchases", flaky)
    f1 = make_voice(storage)
    await f1.monthly_reset_check.coro(f1)
    f2 = make_voice(storage)  # restart
    await f2.monthly_reset_check.coro(f2)
    assert storage.get_purchase(GID, 1, "2026-05", "hours") == 0, "old purchases never cleared after failed clear"


def _admin_interaction():
    i = MagicMock()
    i.response.defer = AsyncMock()
    i.followup.send = AsyncMock()
    i.user.guild_permissions.administrator = True
    i.user.display_name = "adm"
    i.guild = _guild()
    return i


async def test_T8_force_reset_midmonth_keeps_real_previous_archive(storage, monkeypatch):
    # T8: day 15 June, real May archive exists + partial June live stats -> May archive must stay real
    Clock(2026, 6, 15, 12, 0).install(monkeypatch, vt)
    may = {"1": 36000.0, "2": 18000.0}
    storage.archive_voice_stats(GID, 2026, 5, may)
    seed_stats(storage, {"1": 1800.0, "2": 600.0})
    f = make_voice(storage)
    await f.admin_force_reset_cmd.callback(f, _admin_interaction())
    assert archive(storage, 2026, 5) == may


async def test_T8b_force_reset_midmonth_without_archive_does_not_mislabel_partial_month(storage, monkeypatch):
    # T8b: no May archive; partial June stats must not be filed as the May archive
    Clock(2026, 6, 15, 12, 0).install(monkeypatch, vt)
    partial = {"1": 1800.0, "2": 600.0}
    seed_stats(storage, partial)
    f = make_voice(storage)
    await f.admin_force_reset_cmd.callback(f, _admin_interaction())
    assert archive(storage, 2026, 5) != partial, "partial current-month stats archived as previous month"


# --------------------------------------------------------------- channel_track

def _vchan(cid, members):
    c = MagicMock(spec=discord.VoiceChannel)
    c.id = cid
    c.members = members
    return c


def _m(uid):
    m = MagicMock()
    m.id = uid
    m.bot = False
    m.guild.id = GID
    return m


def make_channel_track(storage, bot):
    off = MagicMock(start=MagicMock(), cancel=MagicMock())
    with patch.multiple(ChannelTrackingFeature, update_channel_names=off, monthly_reset_check=off,
                        checkpoint_channel_stats=off):
        return ChannelTrackingFeature(bot, _cfg(storage))


def _chan_archive(storage, cid):
    con = sqlite3.connect(storage.db_path)
    rows = con.execute(
        "SELECT SUM(total_user_seconds) FROM channel_voice_stats_archive WHERE guild_id=? AND channel_id=?",
        (GID, cid)).fetchone()
    con.close()
    return rows[0] or 0.0


async def test_T9_channel_occupancy_before_midnight_booked_to_old_month(storage, monkeypatch):
    # T9: occupied since 23:01 June 30; check runs 00:01 July 1 -> ~59 min must land in June archive
    clock = Clock(2026, 7, 1, 0, 1).install(monkeypatch, ct)
    now = clock.t.timestamp()
    freeze_time_fn(monkeypatch, ct, [now])
    storage.add_tracked_channel(GID, 55)
    storage.save_state(GID, {"last_channel_reset_month": 6})
    f = make_channel_track(storage, _bot(_guild()))
    f.channel_occupancy[55] = {"is_occupied": True, "occupy_start_time": now - 3600}
    await f.monthly_reset_check.coro(f)
    assert _chan_archive(storage, 55) >= 3500, \
        f"June archive={_chan_archive(storage, 55)}, July live={storage.load_channel_voice_stats(GID, 55, '2026-07')}"


async def test_T10_channel_restart_while_occupied_time_not_lost(storage, monkeypatch):
    # T10: A is in tracked channel at restart (RAM lost). B joins later, both leave -> some time must be recorded
    Clock(2026, 6, 10, 12, 0).install(monkeypatch, ct)
    box = [10_000.0]
    freeze_time_fn(monkeypatch, ct, box)
    storage.add_tracked_channel(GID, 55)
    a, b = _m(1), _m(2)
    chan = _vchan(55, [a])
    bot = _bot(_guild())
    bot.get_channel = lambda cid: chan if cid == 55 else None
    f1 = make_channel_track(storage, bot)
    await f1.on_voice_state_update(a, SimpleNamespace(channel=None), SimpleNamespace(channel=chan))
    box[0] += 1000
    f2 = make_channel_track(storage, bot)  # restart, A still inside
    chan.members = [a, b]
    box[0] += 100
    await f2.on_voice_state_update(b, SimpleNamespace(channel=None), SimpleNamespace(channel=chan))
    box[0] += 900
    chan.members = [b]
    await f2.on_voice_state_update(a, SimpleNamespace(channel=chan), SimpleNamespace(channel=None))
    box[0] += 600
    chan.members = []
    await f2.on_voice_state_update(b, SimpleNamespace(channel=chan), SimpleNamespace(channel=None))
    assert storage.load_channel_voice_stats(GID, 55, "2026-06") > 0, "occupied time lost after restart"


# ----------------------------------------------------------------- voice restart

async def test_T11_voice_restart_time_since_checkpoint_recorded(storage, monkeypatch):
    # T11: join t=1000, checkpoint t=1600 (600s saved), restart, leave t=2200 -> total must exceed 600
    box = [1000.0]
    freeze_time_fn(monkeypatch, vt, box)
    storage.save_competitors(GID, {"7": "c"})
    member = _m(7)
    ch = MagicMock()
    ch.id = 5
    f1 = make_voice(storage)
    await f1.on_voice_state_update(member, SimpleNamespace(channel=None), SimpleNamespace(channel=ch))
    box[0] = 1600.0
    f1.checkpoint_voice_stats(GID)
    assert storage.load_voice_stats(GID)["7"] == pytest.approx(600.0)
    f2 = make_voice(storage)  # restart: RAM join times lost
    box[0] = 2200.0
    await f2.on_voice_state_update(member, SimpleNamespace(channel=ch), SimpleNamespace(channel=None))
    assert storage.load_voice_stats(GID)["7"] > 600.0, "time since last checkpoint lost on restart"


# ------------------------------------------------------------------ birthday

def make_birthday(storage, sent):
    ch = MagicMock()
    ch.send = AsyncMock(side_effect=lambda *a, **kw: sent.append(kw))
    bot = _bot(_guild())
    bot.get_channel = lambda cid: ch if cid == 900 else None
    bot.fetch_user = AsyncMock(return_value=SimpleNamespace(display_name="Bob"))
    with patch.object(BirthdayFeature, "birthday_check"):
        return BirthdayFeature(bot, _cfg(storage))


async def test_T12a_birthday_restart_after_post_does_not_post_twice(storage, monkeypatch):
    # T12a: posted at 00:00, restart at 00:30 -> still exactly one post that day
    storage.save_birthdays(GID, {"1": "10/03"})
    sent = []
    Clock(2026, 3, 10, 0, 0).install(monkeypatch, bd)
    f1 = make_birthday(storage, sent)
    await f1.birthday_check.coro(f1)
    Clock(2026, 3, 10, 0, 30).install(monkeypatch, bd)
    f2 = make_birthday(storage, sent)  # restart
    await f2.birthday_check.coro(f2)
    assert len(sent) == 1, f"posted {len(sent)} times"


async def test_T12b_birthday_bot_down_at_midnight_catches_up(storage, monkeypatch):
    # T12b: bot down 00:00-00:59, back at 01:05 -> wish still posted once that day
    storage.save_birthdays(GID, {"1": "10/03"})
    sent = []
    Clock(2026, 3, 10, 1, 5).install(monkeypatch, bd)
    f = make_birthday(storage, sent)
    await f.birthday_check.coro(f)
    assert len(sent) == 1, "birthday missed when bot was down during hour 0"


async def test_T12c_feb29_birthday_wished_once_in_non_leap_year(storage, monkeypatch):
    # T12c: owner decision (2026-12-10): 29/02 birthday, 2027 non-leap: NOT wished (0 times across 28/02 and 01/03)
    storage.save_birthdays(GID, {"1": "29/02"})
    sent = []
    clock = Clock(2027, 2, 28, 0, 5).install(monkeypatch, bd)
    f = make_birthday(storage, sent)
    await f.birthday_check.coro(f)
    Clock(2027, 3, 1, 0, 5).install(monkeypatch, bd)
    await f.birthday_check.coro(f)
    assert len(sent) == 0, f"wished {len(sent)} times"


# ------------------------------------------------------------------- economy

@pytest.mark.parametrize("inst,active", [
    ((2026, 12, 24, 17, 30), True),   # = 25/12 00:30 VN
    ((2026, 12, 25, 17, 30), False),  # = 26/12 00:30 VN
])
def test_T13_builtin_events_use_vn_calendar(storage, monkeypatch, inst, active):
    # T13: Christmas + coin multiplier must follow the VN calendar date, not UTC
    Clock(*inst, tz=pytz.utc).install(monkeypatch, eco)
    ids = [e["id"] for e in eco.get_matching_builtin_events()]
    assert ("christmas" in ids) == active, f"ids={ids}"
    assert eco.get_coin_multiplier(storage, GID) == (2.0 if active else 1.0)


def make_economy(storage, sent):
    ch = MagicMock()
    ch.send = AsyncMock(side_effect=lambda **kw: sent.append(kw["embed"].title))
    g = _guild()
    g.get_channel = lambda cid: ch if cid == 777 else None
    bot = _bot(g)
    with patch.multiple(EconomyFeature, event_notifier=MagicMock(start=MagicMock(), cancel=MagicMock())):
        return EconomyFeature(bot, _cfg(storage), None)


async def test_T14a_event_notifier_announces_end_and_clears_state(storage, monkeypatch):
    # T14a: Christmas active then over -> 'ended' message, last_event_ids cleared
    sent = []
    f = make_economy(storage, sent)
    Clock(2026, 12, 25, 12, 0, tz=pytz.utc).install(monkeypatch, eco)
    await f.event_notifier.coro(f)
    Clock(2026, 12, 26, 12, 0, tz=pytz.utc).install(monkeypatch, eco)
    await f.event_notifier.coro(f)
    assert any("Kết Thúc" in t for t in sent), f"no end message; sent={sent}"
    assert not storage.get_guild_state(GID, "last_event_ids")


async def test_T14b_event_notifier_same_event_next_year_announces_again(storage, monkeypatch):
    # T14b: Christmas 2026 then 2027 -> two 'started' announcements
    sent = []
    f = make_economy(storage, sent)
    for y, d in ((2026, 25), (2026, 26), (2027, 25)):
        Clock(y, 12, d, 12, 0, tz=pytz.utc).install(monkeypatch, eco)
        await f.event_notifier.coro(f)
    assert sum("Bắt Đầu" in t for t in sent) == 2, f"sent={sent}"


async def test_T15_custom_event_24h_ends_at_2359_vn(storage, monkeypatch):
    # T15: created 2026-12-24 20:00 UTC (= 25/12 03:00 VN), duration 24h -> ends 25/12 23:59 VN
    Clock(2026, 12, 24, 20, 0, tz=pytz.utc).install(monkeypatch, eco)
    f = make_economy(storage, [])
    i = _admin_interaction()
    await EconomyFeature.event_create_cmd.callback(f, i, "coin_multiplier", 2.0, 24, "x")
    ev = storage.get_all_events_for_guild(GID)[0]
    end = datetime.fromisoformat(ev["ends_at"])
    if end.tzinfo is None:
        end = pytz.utc.localize(end)
    e = end.astimezone(VN)
    assert (e.year, e.month, e.day, e.hour, e.minute) == (2026, 12, 25, 23, 59), f"ends_at={ev['ends_at']}"


# --------------------------------------------------------------------- audio

def _iv(uid=42, gid=GID):
    i = MagicMock()
    i.response.defer = AsyncMock()
    i.followup.send = AsyncMock()
    i.guild.id = gid
    i.user.id = uid
    return i


def _sfx(tmp_path):
    d = tmp_path / "data" / "sfx"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _gsfx(tmp_path, gid=None):
    # per-guild layout (owner decision): data/sfx/<guild_id>/custom_<uid>.ext
    d = _sfx(tmp_path) / str(GID if gid is None else gid)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _entry(storage, gid_uid=((GID, 42),)):
    for gid, uid in gid_uid:
        storage.save_voice_stats(gid, {str(uid): IMMORTAL_SECS})
    f = make_voice(storage)
    return f, EntryCommandsGroup(f.bot, f)


def _attach(name, data=b"ID3\x03\x00xxxx", raises=None):
    a = MagicMock()
    a.filename = name
    a.size = len(data)

    async def save(path):
        if raises:
            raise raises
        Path(path).write_bytes(data)

    a.save = save
    return a


async def test_U1_upload_save_fails_keeps_previous_file_and_setting(storage, tmp_path, monkeypatch):
    # U1: file.save raises -> old custom_42.mp3 still exists, DB setting unchanged
    monkeypatch.chdir(tmp_path)
    old = _gsfx(tmp_path) / "custom_42.mp3"
    old.write_bytes(b"OLD")
    prev = {"42": {"enabled": True, "type": "tts", "text": "hi"}}
    storage.save_entry_settings(GID, prev)
    f, grp = _entry(storage)
    await grp.entry_upload.callback(grp, _iv(), _attach("x.mp3", raises=OSError("disk")))
    assert old.exists() and old.read_bytes() == b"OLD", "previous custom file destroyed by failed upload"
    assert storage.load_entry_settings(GID) == prev


async def test_U2_tts_modal_gtts_fails_keeps_previous_file(storage, tmp_path, monkeypatch):
    # U2: gTTS raises -> previous custom file must survive
    monkeypatch.chdir(tmp_path)
    old = _gsfx(tmp_path) / "custom_42.mp3"
    old.write_bytes(b"OLD")

    class Boom:
        def __init__(self, *a, **k):
            pass

        def save(self, path):
            raise RuntimeError("gtts down")

    monkeypatch.setattr(vt, "gTTS", Boom)
    modal = EntryTTSModal("42", GID)
    modal.tts_text._value = "hello"
    await modal.on_submit(_iv())
    assert old.exists() and old.read_bytes() == b"OLD", "previous custom file destroyed by failed TTS"


class Rig:
    """Fake ffmpeg / gTTS / voice connect so play_entrance_sound runs offline."""

    def __init__(self, monkeypatch, storage, fail_custom=False):
        self.ff, self.tts = [], []
        self.bot = _bot(_guild())
        self.feature = make_voice(storage, self.bot)
        self.connects = 0
        rig = self

        def fake_ff(path, **kw):
            if fail_custom and "custom_" in str(path):
                raise RuntimeError("ffmpeg decode error")
            rig.ff.append(str(path))
            return MagicMock()

        class FakeTTS:
            def __init__(self, text, **k):
                rig.tts.append(text)

            def save(self, path):
                Path(path).write_bytes(b"tts")

        monkeypatch.setattr(vt.discord, "FFmpegPCMAudio", fake_ff)
        monkeypatch.setattr(vt, "gTTS", FakeTTS)
        self.chan = MagicMock()
        self.chan.id = 5
        self.chan.connect = AsyncMock(side_effect=self._connect)
        self.member = _m(42)
        self.member.display_name = "Bob"

    def _connect(self):
        vc = MagicMock()
        vc.guild.id = GID
        vc.channel.id = 5
        vc.is_playing.return_value = False
        vc.disconnect = AsyncMock(side_effect=lambda: self.bot.voice_clients.remove(vc))
        self.bot.voice_clients.append(vc)
        self.connects += 1
        return vc

    async def play(self, settings):
        await self.feature.play_entrance_sound(self.member, self.chan, "Immortal", settings)


async def test_U3_setting_file_but_file_missing_is_detected(storage, tmp_path, monkeypatch):
    # U3: type=file but file gone. Expectation: detected -> setting cleared/reset (not stuck on type=file
    # forever while silently playing the default TTS every join).
    monkeypatch.chdir(tmp_path)
    _sfx(tmp_path)
    st = {"enabled": True, "type": "file"}
    storage.save_entry_settings(GID, {"42": dict(st)})
    rig = Rig(monkeypatch, storage)
    await rig.play(dict(st))
    after = storage.load_entry_settings(GID).get("42", {})
    assert after.get("type") not in ("file", "tts"), f"setting still {after}, silent fallback forever"


async def test_U5a_zero_byte_custom_file_falls_back_to_tts_and_is_flagged(storage, tmp_path, monkeypatch):
    # U5a: 0-byte custom file -> not played; TTS fallback used; file removed or setting cleared
    monkeypatch.chdir(tmp_path)
    cf = _gsfx(tmp_path) / "custom_42.mp3"
    cf.write_bytes(b"")
    st = {"enabled": True, "type": "file"}
    storage.save_entry_settings(GID, {"42": dict(st)})
    rig = Rig(monkeypatch, storage)
    await rig.play(dict(st))
    assert not any(os.path.basename(p).startswith("custom_") for p in rig.ff), "0-byte file handed to ffmpeg"
    assert rig.tts, "no TTS fallback"
    assert (not cf.exists()) or storage.load_entry_settings(GID).get("42", {}).get("type") != "file"


async def test_U5b_corrupt_custom_file_ffmpeg_error_falls_back_without_leaking_voice_client(storage, tmp_path, monkeypatch):
    # U5b: ffmpeg raises for custom file -> TTS fallback plays; no voice client left connected
    monkeypatch.chdir(tmp_path)
    (_gsfx(tmp_path) / "custom_42.mp3").write_bytes(b"garbage")
    st = {"enabled": True, "type": "file"}
    rig = Rig(monkeypatch, storage, fail_custom=True)
    await rig.play(dict(st))
    assert rig.tts, "no TTS fallback"
    assert rig.bot.voice_clients == [], f"leaked voice clients: {len(rig.bot.voice_clients)}"


async def test_U4_non_audio_bytes_rejected_on_upload(storage, tmp_path, monkeypatch):
    # U4: b'MZ\x90\x00' named x.mp3 must be rejected (magic bytes/ffprobe): no file kept, setting not 'file'
    monkeypatch.chdir(tmp_path)
    _sfx(tmp_path)
    f, grp = _entry(storage)
    iv = _iv()
    await grp.entry_upload.callback(grp, iv, _attach("x.mp3", data=b"MZ\x90\x00"))
    kept = any((tmp_path / "data" / "sfx").rglob("custom_42.*"))
    st = storage.load_entry_settings(GID).get("42", {})
    assert not kept and st.get("type") != "file", f"executable accepted as audio (kept={kept}, settings={st})"


async def test_U6_say_gtts_failure_leaves_no_partial_tts_file(storage, tmp_path, monkeypatch):
    # U6: gTTS writes partial bytes then raises -> no tts_*.mp3 left in data/sfx
    monkeypatch.chdir(tmp_path)
    sfx = _sfx(tmp_path)

    class Partial:
        def __init__(self, *a, **k):
            pass

        def save(self, path):
            Path(path).write_bytes(b"partial")
            raise RuntimeError("network died")

    monkeypatch.setattr(vt, "gTTS", Partial)
    f = make_voice(storage)
    iv = _iv()
    iv.id = 999
    iv.user.voice.channel = MagicMock()
    await f.say_queue.put((iv, "hello"))
    task = asyncio.create_task(f.process_say_queue())
    try:
        for _ in range(100):
            if iv.followup.send.await_count:
                break
            await asyncio.sleep(0.02)
    finally:
        task.cancel()
    assert iv.followup.send.await_count, "queue item never processed"
    assert list(sfx.glob("tts_*")) == [], f"leftover: {[p.name for p in sfx.glob('tts_*')]}"


async def test_U7_lookup_independent_of_cwd(storage, tmp_path, monkeypatch):
    # U7: BEANIE_BASE_DIR points at the data root; cwd elsewhere -> custom file must still be found/played
    base = tmp_path / "root"
    base.mkdir()
    (base / "data" / "sfx" / str(GID)).mkdir(parents=True)
    (base / "data" / "sfx" / str(GID) / "custom_42.mp3").write_bytes(b"ID3\x03\x00xxxx")
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.setenv("BEANIE_BASE_DIR", str(base))
    monkeypatch.chdir(other)
    rig = Rig(monkeypatch, storage)
    await rig.play({"enabled": True, "type": "file"})
    custom = [p for p in rig.ff if "custom_42" in p]
    assert custom and os.path.exists(custom[0]), f"custom file not found from other cwd; played={rig.ff}"


async def test_U8_custom_file_scope(storage, tmp_path, monkeypatch):
    # U8: same user in guilds A and B. Expectation (stated): uploads are per guild, so B's upload must
    # not overwrite A's file (both payloads must still exist on disk afterwards). If design is
    # intentionally global, this documents the data loss for guild A.
    monkeypatch.chdir(tmp_path)
    sfx = _sfx(tmp_path)
    f, grp = _entry(storage, ((GID, 42), (GID + 1, 42)))
    await grp.entry_upload.callback(grp, _iv(42, GID), _attach("a.mp3", data=b"ID3\x03\x00AAAA"))
    await grp.entry_upload.callback(grp, _iv(42, GID + 1), _attach("b.mp3", data=b"ID3\x03\x00BBBB"))
    contents = {p.read_bytes() for p in sfx.rglob("custom_*")}
    assert {b"ID3\x03\x00AAAA", b"ID3\x03\x00BBBB"} <= contents, f"guild A upload overwritten: {contents}"


def test_U9_startup_sfx_cleanup_removes_tts_keeps_custom(tmp_path, monkeypatch):
    # U9: run the real cleanup loop from main.py on_ready
    src = (ROOT / "main.py").read_text(encoding="utf-8")
    start = src.rindex("\n", 0, src.index("# Cleanup orphaned TTS files")) + 1
    end = src.index("# Load feature modules")
    block = textwrap.dedent(src[start:end])
    sfx = _sfx(tmp_path)
    for n in ("custom_1.mp3", "custom_1.ogg", "tts_entrance_9.mp3", "tts_555.mp3"):
        (sfx / n).write_bytes(b"x")
    monkeypatch.chdir(tmp_path)
    import logging
    exec(block, {"os": os, "logging": logging})
    assert sorted(p.name for p in sfx.iterdir()) == ["custom_1.mp3", "custom_1.ogg"]
