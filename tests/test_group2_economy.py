"""Nhom 2: economy correctness (discount-by-key, custom events, hours, atomic purchase, shop view)."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import features.economy as eco
from core.storage import SQLiteStorage
from features.economy import (
    EconomyFeature, SHOP_ITEMS, ShopView, compute_item_discounts, fmt_coins, get_coin_multiplier, process_purchase,
)

GID = 2000
UID = 7
VN = timezone(timedelta(hours=7))


@pytest.fixture
def storage(tmp_path):
    return SQLiteStorage(str(tmp_path))


def add_event(storage, event_type="shop_discount", mult=1.0, discount=0.0, label="Sale", hours=2):
    now = datetime.now(VN)
    return storage.add_event(GID, event_type, "all", mult or discount, (now - timedelta(hours=1)).isoformat(),
                             (now + timedelta(hours=hours)).isoformat(), label,
                             mult=mult, discount=discount, label=label)


def make_cog(storage, voice=None):
    bot = MagicMock()
    bot.guilds = []
    cfg = SimpleNamespace(get_storage=lambda: storage)
    with patch.multiple(EconomyFeature, event_notifier=MagicMock(start=MagicMock(), cancel=MagicMock())):
        return EconomyFeature(bot, cfg, voice)


def interaction(uid=UID):
    i = MagicMock()
    i.response.defer = AsyncMock()
    i.response.edit_message = AsyncMock()
    i.response.send_message = AsyncMock()
    i.followup.send = AsyncMock()
    i.guild.id = GID
    i.user.id = uid
    return i


def join(storage, uid=UID):
    storage.save_competitors(GID, {**storage.load_competitors(GID), str(uid): "1"})


def test_discount_applies_by_item_key(storage):
    join(storage)
    add_event(storage, discount=0.2)
    storage.add_coins(GID, UID, 100.0)
    discounts = compute_item_discounts(storage, GID)
    assert discounts["hours_1"] == 0.2
    ok, _, bal = process_purchase(storage, GID, UID, "hours_1", SHOP_ITEMS["hours_1"], discounts)
    assert ok and bal == 100.0 - 48  # 60 * 0.8, not the full 60
    view = ShopView(make_cog(storage), UID, GID)
    assert view._sale_price("hours_1", SHOP_ITEMS["hours_1"]) == 48
    embed = make_cog(storage)._build_category_embed(GID, UID, "hours")
    assert "**48" in embed.fields[0].value


def test_custom_event_multiplier_and_label(storage):
    assert get_coin_multiplier(storage, GID) == 1.0
    add_event(storage, "coin_multiplier", mult=3.0, label="Triple")
    assert get_coin_multiplier(storage, GID) == 3.0
    assert [e["label"] for e in eco.get_active_events(storage, GID) if e.get("_custom")] == ["Triple"]


def test_custom_event_time_compared_as_datetime(storage):
    # Offsets differ: as strings "...+07:00" > "...+00:00" would misorder; as datetimes it is active.
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    storage.add_event(GID, "coin_multiplier", "all", 2.0, "2026-06-01T18:00:00+07:00",
                      "2026-06-01T20:00:00+07:00", "", mult=2.0)
    assert len(storage.get_active_custom_events(GID, now.isoformat())) == 1  # 11:00-13:00 UTC
    assert storage.get_active_custom_events(GID, (now + timedelta(hours=2)).isoformat()) == []


@pytest.mark.parametrize("etype,value,discount", [
    ("coin_multiplier", float("nan"), 0.0), ("coin_multiplier", float("inf"), 0.0),
    ("coin_multiplier", 11.0, 0.0), ("shop_discount", 150.0, 0.0), ("shop_discount", 0.0, 0.0),
    ("both", 2.0, float("nan")),
])
async def test_event_create_rejects_bad_values(storage, etype, value, discount):
    i = interaction()
    await EconomyFeature.event_create_cmd.callback(make_cog(storage), i, etype, value, 2, "x", discount)
    assert storage.get_all_events_for_guild(GID) == []
    assert "❌" in i.followup.send.call_args.args[0]


@pytest.mark.parametrize("hh,mm", [(0, 10), (12, 0), (20, 37), (23, 50)])
async def test_event_create_end_times(storage, monkeypatch, hh, mm):
    # frozen clock: both events get the SAME starts_at (like a coarse Windows clock) and any time of day works
    fixed = datetime(2026, 12, 10, hh, mm, 5, tzinfo=VN)

    class FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    monkeypatch.setattr(eco, "datetime", FrozenDT)
    cog = make_cog(storage)
    await EconomyFeature.event_create_cmd.callback(cog, interaction(), "shop_discount", 30, 5, "x")
    ev = storage.get_all_events_for_guild(GID)[0]
    s, e = datetime.fromisoformat(ev["starts_at"]), datetime.fromisoformat(ev["ends_at"])
    assert s.utcoffset() == e.utcoffset() == timedelta(hours=7)
    assert e - s == timedelta(hours=5)  # < 24h is exact
    assert compute_item_discounts(storage, GID)["hours_1"] == 0.3
    await EconomyFeature.event_create_cmd.callback(cog, interaction(), "coin_multiplier", 2, 48, "y")
    ev = storage.get_all_events_for_guild(GID)[0]  # newest first
    e = datetime.fromisoformat(ev["ends_at"])
    assert (e.hour, e.minute) == (23, 59) and e.date() == (datetime.fromisoformat(ev["starts_at"]) + timedelta(days=1)).date()


def test_eco_hours_not_double_counted(storage):
    join(storage)
    storage.add_coins(GID, UID, 1000.0)
    ok, _, _ = process_purchase(storage, GID, UID, "hours_5", SHOP_ITEMS["hours_5"])
    assert ok
    assert storage.load_voice_stats(GID)[str(UID)] == 5 * 3600
    voice = MagicMock()
    voice.load_voice_stats = storage.load_voice_stats
    voice.get_user_rank = MagicMock(return_value=(None, None, [], 1.0))
    i = interaction()
    asyncio.run(EconomyFeature.eco_cmd.callback(make_cog(storage, voice), i))
    voice.get_user_rank.assert_called_once_with(5.0)  # not 10.0


def test_failed_hours_credit_rolls_back_everything(storage, monkeypatch):
    join(storage)
    storage.add_coins(GID, UID, 500.0)

    async def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(storage, "_add_voice_seconds", boom)
    ok, msg, bal = process_purchase(storage, GID, UID, "hours_1", SHOP_ITEMS["hours_1"])
    assert not ok and bal == 500.0
    assert storage.get_balance(GID, UID) == 500.0
    assert storage.get_all_purchases(GID, UID, datetime.now().strftime("%Y-%m")) == {}
    assert storage.load_voice_stats(GID) == {}


async def test_on_timeout_disables_buttons_and_survives_deleted_message(storage):
    view = ShopView(make_cog(storage), UID, GID)
    view.message = MagicMock()
    view.message.edit = AsyncMock()
    await view.on_timeout()
    assert view.is_finished() and all(c.disabled for c in view.children)
    view.message.edit.assert_awaited_once_with(view=view)
    view.message.edit = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone"))
    await view.on_timeout()  # no exception


async def test_double_click_buys_once(storage):
    join(storage)
    storage.add_coins(GID, UID, 1000.0)
    view = ShopView(make_cog(storage), UID, GID)
    i1, i2 = interaction(), interaction()

    async def slow_edit(**kw):
        await asyncio.sleep(0.05)

    i1.response.edit_message = AsyncMock(side_effect=slow_edit)
    info = SHOP_ITEMS["hours_1"]
    await asyncio.gather(view._execute_purchase(i1, "hours_1", info), view._execute_purchase(i2, "hours_1", info))
    assert storage.get_balance(GID, UID) == 940.0
    i2.response.send_message.assert_awaited_once()
    assert not eco._PURCHASES_IN_FLIGHT


@pytest.mark.parametrize("given,stored", [(1, 0.01), (0.5, 0.5), (20, 0.2), (100, 1.0)])
async def test_event_create_discount_semantics(storage, given, stored):
    i = interaction()
    await EconomyFeature.event_create_cmd.callback(make_cog(storage), i, "shop_discount", given, 2, "x")
    ev = storage.get_active_custom_events(GID, datetime.now(VN).isoformat())[0]
    assert ev["discount"] == pytest.approx(stored)
    msg = i.followup.send.call_args.args[0]
    assert f"{round(min(stored, 0.8) * 100)}% Off Shop" in msg and "(VN)" in msg


async def test_event_create_shows_real_end_for_multi_day(storage):
    i = interaction()
    await EconomyFeature.event_create_cmd.callback(make_cog(storage), i, "coin_multiplier", 2, 48, "y")
    ev = storage.get_all_events_for_guild(GID)[0]
    end = datetime.fromisoformat(ev["ends_at"]).strftime("%d/%m/%Y 23:59:59")
    assert end in i.followup.send.call_args.args[0]


async def test_price_change_between_confirm_and_click_aborts(storage):
    join(storage)
    storage.add_coins(GID, UID, 1000.0)
    add_event(storage, discount=0.5)
    view = ShopView(make_cog(storage), UID, GID)
    info = SHOP_ITEMS["hours_1"]
    await view._on_item_click(interaction(), "hours_1", info)  # confirmed at 30
    storage.deactivate_guild_events(GID)  # event ends before the click
    i = interaction()
    await view._execute_purchase(i, "hours_1", info)
    assert storage.get_balance(GID, UID) == 1000.0
    assert "Price Changed" in i.response.edit_message.call_args.kwargs["embed"].title
    assert view.discounts == {}


def test_expired_event_unparsable_row_skipped(storage):
    storage.add_event(GID, "coin_multiplier", "all", 2.0, "garbage", "garbage", "", mult=2.0)
    add_event(storage, "coin_multiplier", mult=3.0)
    assert get_coin_multiplier(storage, GID) == 3.0


def test_coin_multiplier_capped_at_10(storage):
    for _ in range(3):
        add_event(storage, "coin_multiplier", mult=5.0)
    assert get_coin_multiplier(storage, GID) == 10.0


def test_non_competitor_cannot_buy_hours(storage):
    storage.add_coins(GID, UID, 1000.0)
    ok, msg, bal = process_purchase(storage, GID, UID, "hours_1", SHOP_ITEMS["hours_1"])
    assert not ok and "/rank add" in msg and bal == 1000.0
    assert storage.load_voice_stats(GID) == {}
    ok, _, _ = process_purchase(storage, GID, UID, "sound_1" if "sound_1" in SHOP_ITEMS else next(
        k for k, v in SHOP_ITEMS.items() if v["type"] != "hours"), next(
        v for v in SHOP_ITEMS.values() if v["type"] != "hours"))
    assert ok  # non-hour items stay purchasable


def test_fmt_coins():
    assert fmt_coins(12.0) == "12" and fmt_coins(12.34) == "12.3" and fmt_coins(0.0) == "0"
