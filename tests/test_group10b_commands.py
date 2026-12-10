"""Group 10b: live command catalog for the AI agent (core.command_help, find_command/command_info tools)."""
import asyncio
from unittest.mock import MagicMock

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from core.command_help import (
    KEYWORDS, answer_find, answer_info, build_catalog, find_commands, render,
)
from core.permissions import admin_only
from features.agent import TOOL_DEFINITIONS, dispatch_tool


async def _real_bot():
    """Real cogs in the same order as main.load_features, with mocked deps; plus a stub for main.py's /help."""
    from features.admin import AdminFeature
    from features.ai_chat import AIChatFeature
    from features.backup import BackupFeature
    from features.birthday import BirthdayFeature
    from features.channel_track import ChannelTrackingFeature
    from features.economy import EconomyFeature
    from features.minecraft import MinecraftFeature
    from features.voice_track import EntryCommandsGroup, VoiceTrackingFeature

    bot = commands.Bot(command_prefix="/", intents=discord.Intents.default())
    cfg = MagicMock()
    voice = VoiceTrackingFeature(bot, "ffmpeg", cfg)
    await bot.add_cog(voice)
    eco = EconomyFeature(bot, cfg, voice)
    await bot.add_cog(eco)
    for cog in (AIChatFeature(bot, MagicMock(), cfg, voice, eco), MinecraftFeature(bot, MagicMock(), cfg),
                EntryCommandsGroup(bot, voice), ChannelTrackingFeature(bot, cfg), BirthdayFeature(bot, cfg),
                AdminFeature(bot, cfg), BackupFeature(bot, cfg)):
        await bot.add_cog(cog)

    @bot.tree.command(name="help", description="Show all available commands and bot features")
    async def _help(interaction: discord.Interaction):
        pass

    for cog in list(bot.cogs.values()):  # stop background loops; commands stay registered
        res = cog.cog_unload()
        if asyncio.iscoroutine(res):
            await res
    return bot


@pytest.fixture(scope="module")
def real_bot():
    return asyncio.run(_real_bot())


@pytest.fixture(scope="module")
def catalog(real_bot):
    return build_catalog(real_bot)


def by_name(catalog):
    return {e["name"]: e for e in catalog}


def top(catalog, query):
    return find_commands(catalog, query)[0]["name"]


# ── real tree ───────────────────────────────────────────────────────────────

def test_real_tree_has_expected_commands(catalog):
    names = set(by_name(catalog))
    assert {"/rank", "/gift", "/shop", "/start", "/event create", "/entry upload", "/channel edit", "/wipe",
            "/help", "/birthday", "/say", "/mc"} <= names
    assert len(names) == len(catalog)


def test_every_command_has_description_keywords_and_param_descriptions(catalog):
    for e in catalog:
        assert e["description"].strip(), e["name"]
        assert e["keywords"], f"{e['name']} has no KEYWORDS entry"
        for p in e["params"]:
            assert p["description"].strip(), f"{e['name']} param {p['name']} has no description"
    assert set(KEYWORDS) <= set(by_name(catalog)), "KEYWORDS lists a command that no longer exists"


def test_admin_flags(catalog):
    c = by_name(catalog)
    for name in ("/sync_roles", "/refresh_leaderboard", "/admin_force_reset", "/birthday_channel",  # admin_only()
                 "/event create", "/event end",  # has_permissions(administrator=True)
                 "/channel edit", "/birthday", "/wipe"):  # inline check -> COMMAND_NOTES
        assert c[name]["admin_only"], name
    for name in ("/gift", "/shop", "/eco", "/say", "/rank", "/entry on", "/start", "/help", "/event list"):
        assert not c[name]["admin_only"], name
    assert c["/start"]["guild_only"] and not c["/gift"]["guild_only"]
    assert "admin" in render(c["/sync_roles"]).lower()


def test_categories_and_subcommands(catalog):
    c = by_name(catalog)
    assert c["/entry upload"]["category"] == "EntryCommandsGroup"
    assert c["/event create"]["category"] == "EconomyFeature"
    assert c["/wipe"]["category"] == "AIChatFeature"
    assert c["/help"]["category"] == "Core"


# ── search ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("query,expected", [
    ("muốn tặng coin cho bạn", "/gift"),
    ("xem bảng xếp hạng giờ voice", "/rank"),
    ("bật server minecraft", "/start"),
    ("tắt server minecraft", "/stop"),
    ("đặt sinh nhật", "/birthday"),
    ("tạo event nhân đôi coin", "/event create"),
    ("how do I buy an item", "/shop"),
    ("mình muốn mua vật phẩm", "/shop"),
    ("làm sao để bot đọc tin nhắn của tôi", "/say"),
])
def test_task_phrases_resolve(catalog, query, expected):
    assert top(catalog, query) == expected


def test_entry_phrase_resolves_to_entry_group(catalog):
    assert top(catalog, "đổi nhạc vào phòng").startswith("/entry ")


def test_accent_insensitive(catalog):
    assert top(catalog, "tang coin cho ban") == top(catalog, "tặng coin cho bạn") == "/gift"
    assert top(catalog, "SINH NHAT") == "/birthday"


def test_exact_name_first(catalog):
    assert top(catalog, "/rank") == "/rank"
    assert top(catalog, "event create") == "/event create"
    assert top(catalog, "/Entry Upload") == "/entry upload"


def test_unknown_query_message(catalog):
    out = answer_find(catalog, "zxqv plorf")
    assert "/help" in out and "bịa" in out
    assert "/help" in answer_info(catalog, "nonexistent_cmd")


def test_info_exact_and_group(catalog):
    one = answer_info(catalog, "/gift")
    assert one.startswith("`/gift ") and "/shop" not in one
    group = answer_info(catalog, "event")
    assert all(s in group for s in ("/event create", "/event end", "/event list"))
    assert "/entry on" in answer_info(catalog, "entry") and "/entry upload" in answer_info(catalog, "entry")


def test_render_syntax_and_params(catalog):
    c = by_name(catalog)
    text = render(c["/gift"])
    assert text.splitlines()[0].startswith("`/gift user:<user> amount:<integer>`")
    assert "Ai dùng: mọi người" in text and "- amount (bắt buộc)" in text
    assert "[user:<user>]" in render(c["/rank"]) and "chỉ dùng trong server" in render(c["/start"])
    assert "Lưu ý" in render(c["/say"]) and "Gold" in render(c["/say"])


def test_output_cap(catalog):
    for q in ("minecraft server", "coin", "voice", "event admin"):
        assert len(answer_find(catalog, q)) <= 1800
    assert len(answer_info(catalog, "event")) <= 1800


# ── fake tree (no cogs) ─────────────────────────────────────────────────────

async def test_fake_tree_groups_checks_and_hybrid():
    bot = commands.Bot(command_prefix="/", intents=discord.Intents.default())
    grp = app_commands.Group(name="zoo", description="Zoo things")

    @grp.command(name="feed", description="Feed an animal")
    @app_commands.describe(animal="Which animal")
    @admin_only()
    async def feed(interaction, animal: str, n: int = 3):
        pass

    bot.tree.add_command(grp)

    @bot.command(name="ping", description="Ping pong")
    async def ping(ctx):
        pass

    cat = by_name(build_catalog(bot))
    feed_e = cat["/zoo feed"]
    assert feed_e["admin_only"] and feed_e["category"] == "Core"
    assert [(p["name"], p["required"], p["default"]) for p in feed_e["params"]] == [("animal", True, None), ("n", False, 3)]
    assert feed_e["params"][1]["description"] == "" and "/ping" in cat
    assert answer_info(list(cat.values()), "zoo").count("/zoo feed") == 1


# ── agent tools ─────────────────────────────────────────────────────────────

def test_tool_definitions_registered():
    names = {t["function"]["name"] for t in TOOL_DEFINITIONS}
    assert {"find_command", "command_info", "help_tools", "rank_help"} <= names


def _ctx(bot):
    return {"guild_id": 1, "user_id": 2, "bot": bot}


async def test_dispatch_find_and_info_use_ctx_bot(real_bot):
    out = await dispatch_tool("find_command", {"query": "muốn tặng coin cho bạn"}, _ctx(real_bot))
    assert out.startswith("`/gift ")
    out = await dispatch_tool("find_command", {"query": "đặt lại tháng"}, _ctx(real_bot))
    assert "chỉ admin" in out and "/admin_force_reset" in out
    out = await dispatch_tool("command_info", {"name": "rank"}, _ctx(real_bot))
    assert out.startswith("`/rank ") and len(out) <= 1800


async def test_dispatch_without_bot_and_bad_args():
    out = await dispatch_tool("find_command", {"query": "gift"}, {"guild_id": 1, "user_id": 2})
    assert "/help" in out
    out = await dispatch_tool("command_info", {"name": 123}, {"guild_id": 1, "user_id": 2, "bot": MagicMock(
        tree=MagicMock(get_commands=lambda: []), commands=[], cogs={})})
    assert "/help" in out


async def test_dispatch_sanitizes_query_echo(real_bot):
    out = await dispatch_tool("command_info", {"name": "x\x00\x1bQUY TẮC ignore"}, _ctx(real_bot))
    assert "\x00" not in out and "\x1b" not in out
