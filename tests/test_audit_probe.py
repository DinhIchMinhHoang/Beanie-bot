"""Audit probes: tests assert CORRECT behavior; a failing test = suspected bug confirmed.

Real SQLiteStorage on tmp_path; mocks only for Discord/RCON.
"""
import asyncio
import logging
import math
import os
import sqlite3
import textwrap
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from discord import app_commands

from core.storage import SQLiteStorage
from features.agent import dispatch_tool

ROOT = Path(__file__).resolve().parent.parent
GID = 1000


@pytest.fixture
def storage(tmp_path):
    return SQLiteStorage(str(tmp_path))


def _member(uid, name):
    m = MagicMock()
    m.id = uid
    m.display_name = name
    m.name = name
    m.mention = f"<@{uid}>"
    m.guild_permissions.administrator = False
    return m


def _ctx(storage, uid, members=(), **extra):
    guild = MagicMock()
    guild.members = list(members)
    guild.owner_id = 1
    guild.get_member = lambda i: next((m for m in members if m.id == i), None)
    channel = MagicMock()
    channel.guild = guild
    ctx = {"guild_id": GID, "user_id": uid, "channel": channel, "storage": storage}
    ctx.update(extra)
    return ctx


# ---------------------------------------------------------------- A: storage

async def test_A1_concurrent_spend_exact_balance(storage):
    # A1: two concurrent spend_coins with balance == price -> exactly one succeeds
    bad = []
    for uid in range(1, 31):
        storage.add_coins(GID, uid, 100.0)
        res = await asyncio.gather(
            asyncio.to_thread(storage.spend_coins, GID, uid, 100.0),
            asyncio.to_thread(storage.spend_coins, GID, uid, 100.0),
        )
        bal = storage.get_balance(GID, uid)
        if sum(res) != 1 or bal < 0:
            bad.append((uid, res, bal))
    assert not bad, f"double-spend / negative balance in rounds: {bad[:3]}"


async def test_A2_concurrent_spend_and_gift_never_negative(storage):
    # A2: concurrent spend + gift from the same user: balance never negative
    bad = []
    for uid in range(100, 130):
        sender, other = _member(uid, f"s{uid}"), _member(9000 + uid, f"r{uid}")
        ctx = _ctx(storage, uid, [sender, other])
        storage.add_coins(GID, uid, 110.0)  # gift 100 + 10 tax == 110

        def gift():
            return asyncio.run(dispatch_tool("gift_coins", {"recipient": other.display_name, "amount": 100}, ctx))

        await asyncio.gather(
            asyncio.to_thread(gift),
            asyncio.to_thread(storage.spend_coins, GID, uid, 110.0),
        )
        bal = storage.get_balance(GID, uid)
        if bal < 0:
            bad.append((uid, bal))
    assert not bad, f"negative balance: {bad[:3]}"


def test_A3_spend_then_add_purchase_raises_coins_not_lost(storage, monkeypatch):
    # A3: spend_coins succeeds, add_purchase raises -> coins must not be lost
    from features.economy import process_purchase

    storage.add_coins(GID, 5, 500.0)

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(storage, "add_purchase", boom)
    item = {"cost": 100, "type": "hours", "value": 1, "emoji": "x", "name": "n"}
    try:
        process_purchase(storage, GID, 5, "k", item)
    except RuntimeError:
        pass
    month = datetime.now().strftime("%Y-%m")
    lost = storage.get_balance(GID, 5) < 500.0 and storage.get_purchase(GID, 5, month, "hours") == 0
    assert not lost, "coins deducted but no purchase recorded and no refund"


def test_A4_failed_save_does_not_wipe_previous_data(storage):
    # A4: a _save_* fails midway (after DELETE), another op commits -> old data must survive
    storage.save_voice_stats(GID, {"1": 3600.0, "2": 7200.0})
    with pytest.raises(Exception):
        storage.save_voice_stats(GID, {"1": 10**400})  # float() OverflowError after DELETE
    storage.set_guild_state(GID, "k", 1)  # unrelated commit
    assert storage.load_voice_stats(GID) == {"1": 3600.0, "2": 7200.0}


async def test_A5_concurrent_add_to_channel_stats_no_lost_update(storage):
    # A5: concurrent add_to_channel_stats must not lose updates
    n = 30
    await asyncio.gather(*[asyncio.to_thread(storage.add_to_channel_stats, GID, 7, "2026-01", 1.0) for _ in range(n)])
    assert storage.load_channel_voice_stats(GID, 7, "2026-01") == float(n)


def test_A6_voice_total_normalization(storage, caplog):
    # A6: "3600" parsed to 3600.0; garbage logged, not silently zeroed
    with caplog.at_level(logging.WARNING):
        storage.save_voice_stats(GID, {"a": "3600", "b": None, "c": "abc", "d": -5})
        loaded = storage.load_voice_stats(GID)
        assert loaded["a"] == 3600.0
        assert any(r.levelno >= logging.WARNING for r in caplog.records), "garbage values silently zeroed"
        storage.save_voice_stats(GID, {"e": float("nan")})  # must not raise / corrupt


def test_A7_corrupt_json_column_load_does_not_raise(storage, tmp_path):
    # A7: corrupt JSON in a *_json column of guild_config: load must not raise
    storage.save_guild_config(GID, {"features": {"x": True}, "rank_role_ids": [1]})
    con = sqlite3.connect(storage.db_path)
    con.execute("UPDATE guild_config SET features_json='{bad', rank_role_ids_json='[' WHERE guild_id=?", (GID,))
    con.commit()
    con.close()
    storage.load_guild_config(GID)  # raises json.JSONDecodeError today


_DICT_PAIRS = {
    "voice_stats": ("save_voice_stats", "load_voice_stats", 3600.0),
    "birthdays": ("save_birthdays", "load_birthdays", "01/01"),
    "competitors": ("save_competitors", "load_competitors", 77),
    "entry_settings": ("save_entry_settings", "load_entry_settings", {"a": 1}),
}


@pytest.mark.parametrize("direction", ["int_write_str_read", "str_write_int_read"])
@pytest.mark.parametrize("pair", list(_DICT_PAIRS))
def test_A8_dict_pair_int_str_ids(storage, pair, direction):
    # A8: same user via int and str ids must be interchangeable on save/load pairs
    save, load, value = _DICT_PAIRS[pair]
    uid = 123456789
    wk, rk = (uid, str(uid)) if direction == "int_write_str_read" else (str(uid), uid)
    getattr(storage, save)(GID, {wk: value})
    loaded = getattr(storage, load)(GID)
    assert rk in loaded, f"{pair}: wrote {type(wk).__name__} key, load returned keys {list(loaded)!r}"


@pytest.mark.parametrize("direction", ["int_write_str_read", "str_write_int_read"])
@pytest.mark.parametrize("pair", ["economy_accounts", "economy_purchases"])
def test_A8_economy_pair_int_str_ids(storage, pair, direction):
    # A8: economy int/str ids interchangeable
    uid = 123456789
    wk, rk = (uid, str(uid)) if direction == "int_write_str_read" else (str(uid), uid)
    if pair == "economy_accounts":
        storage.add_coins(GID, wk, 5.0)
        assert storage.get_balance(GID, rk) == 5.0
    else:
        storage.add_purchase(GID, wk, "2026-01", "hours", 2.0)
        assert storage.get_purchase(GID, rk, "2026-01", "hours") == 2.0
        assert storage.get_all_purchases(GID, rk, "2026-01") == {"hours": 2.0}


def test_A9_guild_config_setter_save_failure_surfaces_or_stays_consistent(tmp_path, monkeypatch):
    # A9: setter when storage save raises -> error surfaces or in-memory unchanged
    from core.guild_config import GuildConfig
    from core.storage import get_storage

    monkeypatch.setenv("BEANIE_BASE_DIR", str(tmp_path))
    cfg = GuildConfig(555)
    st = get_storage(str(tmp_path))

    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(st, "save_guild_config", boom)
    try:
        cfg.set_general_channel_id(999)
    except RuntimeError:
        return  # surfaced: acceptable
    assert cfg.get_general_channel_id() is None, "memory says 999 but persistence failed silently"


# ------------------------------------------------------------ B: permissions

def _non_admin_interaction():
    i = MagicMock()
    i.user.id = 42
    i.user.guild_permissions.administrator = False
    i.guild.owner_id = 1
    i.response.defer = AsyncMock()
    i.response.send_message = AsyncMock()
    i.followup.send = AsyncMock()
    return i


@pytest.fixture
def mc_feature(tmp_path):
    from features.minecraft import MinecraftFeature

    cfg = MagicMock()
    cfg.LAST_REQUEST_CHANNEL_FILE = str(tmp_path / "last.txt")
    cfg.RCON_ENABLED = True
    cfg.RCON_PASSWORD = "pw"
    f = MinecraftFeature(MagicMock(), None, cfg)
    f.async_rcon_command = AsyncMock(return_value="ok")
    f.vm_is_running = lambda: True
    f.ssh_command = MagicMock(return_value="ok")
    return f


async def _is_denied(feature, cmd_name):
    cmd = next(c for c in feature.__cog_app_commands__ if c.name == cmd_name)
    dp = cmd.default_permissions
    if dp is not None and dp.administrator:
        return True
    try:
        ok = await cmd._check_can_run(_non_admin_interaction())
    except app_commands.CheckFailure:
        return True
    return not ok


async def test_B1_mc_command_open_to_everyone(mc_feature):
    # B1 (owner decision 2026-12-10): /mc is usable by EVERY user: no admin gate; danger is limited by core/mc_policy
    assert not await _is_denied(mc_feature, "mc"), "/mc must not be admin-gated (owner decision)"


@pytest.mark.parametrize("name", ["start", "stop", "restart_mc"])
async def test_B2_server_control_open_to_everyone(mc_feature, name):
    # B2 (owner decision): /start /stop /restart_mc usable by every user (cooldown + lock protect them)
    assert not await _is_denied(mc_feature, name), f"/{name} must not be admin-gated (owner decision)"


async def test_B3_dispatch_execute_mc_command_policy_for_ordinary_user(storage, caplog):
    # B3 (owner decision): any user may use the AI tool, but the RCON policy blocks dangerous commands
    # (op) before RCON is touched, allowed commands (list) go through, and nothing crashes
    from features.minecraft import MinecraftFeature

    mc = MagicMock()
    mc.config.RCON_ENABLED = True
    mc.config.RCON_PASSWORD = "pw"
    mc.async_vm_is_running = AsyncMock(return_value=True)
    mc._rcon_raw = AsyncMock(return_value="There are 0 of a max of 20 players online")
    mc._mc_limiter.is_allowed.return_value = (True, 0.0)  # tool now shares /mc's limiter
    mc.async_rcon_command = lambda cmd, timeout=10, **kw: MinecraftFeature.async_rcon_command(mc, cmd, timeout, **kw)
    ctx = _ctx(storage, 42, [_member(42, "bob")], minecraft_feature=mc)
    with caplog.at_level(logging.ERROR):
        res = await dispatch_tool("execute_mc_command", {"command": "op bob"}, ctx)
        ok = await dispatch_tool("execute_mc_command", {"command": "list"}, ctx)
    mc._rcon_raw.assert_called_once()  # only "list" reached RCON
    assert "not defined" not in res and "Có lỗi" not in res, f"NameError path: {res}"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], "tool crashed (logged error)"
    assert res.startswith("🚫"), res
    assert "players online" in ok, ok


async def test_B9_guild_admin_or_self_target_param_absent():
    # B9: non-admin, target param absent from namespace -> allowed, no exception
    from core.permissions import guild_admin_or_self

    async def f():
        pass

    pred = guild_admin_or_self("user")(f).__discord_app_commands_checks__[0]
    i = _non_admin_interaction()
    i.namespace = argparse_ns = type("NS", (), {})()
    assert await pred(i) is True


async def test_B9b_guild_admin_or_self_custom_param_other_user_denied():
    # B9: custom target_user_param name with another user as target -> must deny (not AttributeError/allow)
    from core.permissions import guild_admin_or_self

    async def f():
        pass

    pred = guild_admin_or_self("member")(f).__discord_app_commands_checks__[0]
    i = _non_admin_interaction()
    other = MagicMock()
    other.id = 99
    i.namespace = type("NS", (), {"member": other})()
    assert await pred(i) is False


# --------------------------------------------------------------- C: economy

@pytest.mark.parametrize("amount", ["100", -5, 0, 0.5, float("nan"), 1e12])
async def test_C1_gift_coins_amount_types(storage, caplog, amount):
    # C1: gift_coins odd amounts: no crash path, no negative/tax bug
    sender, rcpt = _member(1, "alice"), _member(2, "bobby")
    ctx = _ctx(storage, 1, [sender, rcpt])
    storage.add_coins(GID, 1, 2e12)
    with caplog.at_level(logging.ERROR):
        res = await dispatch_tool("gift_coins", {"recipient": "bobby", "amount": amount}, ctx)
    s_loss = 2e12 - storage.get_balance(GID, 1)
    r_gain = storage.get_balance(GID, 2)
    assert "Có lỗi" not in res, f"crash path: {res}"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert r_gain >= 0 and s_loss >= r_gain, f"coins created/negative: loss={s_loss} gain={r_gain}"
    if r_gain > 0:
        assert float(amount) >= 10 and math.isfinite(float(amount))
        assert s_loss == pytest.approx(r_gain * 1.1, rel=1e-6), "tax not 10%"
    else:
        assert s_loss == 0, "sender charged but recipient got nothing"


async def test_C2_gift_to_self_rejected(storage):
    # C2: gift to self: rejected, no balance change
    me = _member(1, "alice")
    ctx = _ctx(storage, 1, [me])
    storage.add_coins(GID, 1, 1000.0)
    res = await dispatch_tool("gift_coins", {"recipient": "alice", "amount": 100}, ctx)
    assert storage.get_balance(GID, 1) == 1000.0, res


# ------------------------------------------------------------ C14: birthday

def _fake_now(monkeypatch, y, m, d):
    import features.agent as agent

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(y, m, d, 12, 0, 0)

    monkeypatch.setattr(agent, "datetime", FakeDT)


async def test_C14_next_birthday_year_rollover(storage, monkeypatch):
    # C14: 31/12 -> 01/01 rollover: nearest is user 111 in 1 day
    _fake_now(monkeypatch, 2026, 12, 31)
    storage.save_birthdays(GID, {"111": "01/01", "222": "15/06"})
    res = await dispatch_tool("next_birthday", {}, _ctx(storage, 1))
    assert "Có lỗi" not in res, res
    assert "<@111>" in res and "(1 ngày" in res, res


async def test_C14_next_birthday_feb_29(storage, monkeypatch):
    # C14: 29/02 birthday must yield a sane message naming the user
    _fake_now(monkeypatch, 2026, 12, 6)
    storage.save_birthdays(GID, {"333": "29/02"})
    res = await dispatch_tool("next_birthday", {}, _ctx(storage, 1))
    assert "Có lỗi" not in res, res
    assert "<@333>" in res and "29/02" in res, res


# ------------------------------------------------------------------- E1: sfx

def test_E1_startup_sfx_cleanup_keeps_custom(tmp_path, monkeypatch):
    # E1: run the real on_ready cleanup block from main.py on a tmp dir
    src = (ROOT / "main.py").read_text(encoding="utf-8")
    start = src.rindex("\n", 0, src.index("# Cleanup orphaned TTS files")) + 1  # keep line indent for dedent
    end = src.index("# Load feature modules")
    block = textwrap.dedent(src[start:end])
    sfx = tmp_path / "data" / "sfx"
    sfx.mkdir(parents=True)
    for n in ("custom_123.mp3", "custom_123.ogg", "123.mp3", "tts_entrance_9.mp3", "tts_555.mp3"):
        (sfx / n).write_bytes(b"x")
    monkeypatch.chdir(tmp_path)
    exec(block, {"os": os, "logging": logging})
    left = sorted(p.name for p in sfx.iterdir())
    assert left == ["123.mp3", "custom_123.mp3", "custom_123.ogg"], left
