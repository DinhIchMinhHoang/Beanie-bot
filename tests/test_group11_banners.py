"""Group 11: Hall of Fame / birthday banners (clean embeds, no code font) and v3.0.0 patch notes."""
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import features.birthday as bd
import features.voice_track as vt
from core.banners import (
    build_birthday_embed, build_hall_of_fame_embeds, format_duration, sanitize_name,
)
from core.storage import SQLiteStorage
from tests.test_audit_time_audio import (
    GID, Clock, _admin_interaction, _bot, _guild, make_birthday, make_voice, seed_stats,
)

ROOT = Path(__file__).resolve().parent.parent
HOSTILE = [
    "@everyone", "<@123>", "**bold**", "_it_ ~~s~~ ||spoil||", "`code`", "```block```",
    "x" * 500, "line1\nline2\r\nline3", "[click](http://x)", "> quote", "@here <@&5>",
]


@pytest.fixture
def storage(tmp_path):
    return SQLiteStorage(str(tmp_path))


def entries(n):
    return [{"display_name": f"User{i}", "hours": 500 - i * 1.37, "rank_name": "Iron"} for i in range(n)]


def texts(embeds):
    out = []
    for e in embeds:
        out += [e.title or "", e.description or "", e.footer.text or ""]
        out += [x for f in e.fields for x in (f.name, f.value)]
    return out


# ------------------------------------------------------------ format_duration

@pytest.mark.parametrize("h,exp", [
    (0, "0h 00m"), (-5, "0h 00m"), (float("nan"), "0h 00m"), (float("inf"), "0h 00m"), (None, "0h 00m"),
    (12.0 + 5 / 60 + 0.001, "12h 05m"), (123.75, "123h 45m"), (0.5, "0h 30m"), (1, "1h 00m"),
])
def test_format_duration(h, exp):
    assert format_duration(h) == exp


# ------------------------------------------------------------ hall of fame

@pytest.mark.parametrize("n", [0, 1, 3, 11, 60, 400])
def test_hof_sizes(n):
    embeds = build_hall_of_fame_embeds(entries(n), period_label="05/2026", footer="foot")
    assert 1 <= len(embeds) <= 10
    assert all(len(e.description) <= 4096 for e in embeds)
    assert sum(len(e) for e in embeds) <= 6000
    assert all("`" not in t for t in texts(embeds))
    assert all(not e.fields for e in embeds)
    assert embeds[-1].footer.text == "foot"
    assert embeds[0].title == "🏆 HỘI ĐƯỜNG DANH VỌNG"
    assert "05/2026" in embeds[0].description
    joined = "\n".join(e.description for e in embeds)
    assert sum(joined.count(m) for m in "🥇🥈🥉") == min(n, 3)
    if n == 0:
        assert "Chưa có ai trong bảng xếp hạng tháng này." in joined
    if n > 50:
        assert f"… và {n - 50} người khác" in embeds[-1].description
        assert "User50" not in joined and "User49" in joined
    else:
        assert "người khác" not in joined


def test_hof_layout_and_order():
    embeds = build_hall_of_fame_embeds(entries(12), period_label="05/2026", footer="f", thumbnail_url="http://a/b.png")
    d = embeds[0].description
    assert d.index("🥇 **User0**") < d.index("🥈 **User1**") < d.index("🥉 **User2**") < d.index("**Các hạng tiếp theo**")
    assert "**4.** User3 — " in d and "**10.** User9 — " in d
    assert "━━━━━━━━━━━━━━━━━━" in d
    assert embeds[1].title == "🏆 Hạng 11–12"
    assert "**11.** User10" in embeds[1].description and "🥇" not in embeds[1].description
    assert embeds[0].thumbnail.url == "http://a/b.png"
    assert embeds[1].footer.text == "f" and not embeds[0].footer.text


def test_hof_no_thumbnail_by_default():
    assert build_hall_of_fame_embeds(entries(2), period_label="x", footer="f")[0].thumbnail.url is None


def test_hof_hostile_names_neutralised():
    es = [{"display_name": h, "hours": 100 - i, "rank_name": "Iron"} for i, h in enumerate(HOSTILE)]
    embeds = build_hall_of_fame_embeds(es, period_label="05/2026", footer="f")
    body = "\n".join(e.description for e in embeds)
    assert "@everyone" not in body and "@here" not in body
    assert "<@" not in body and "](" not in body and "[" not in body
    assert "`" not in body and "x" * 33 not in body
    assert "****" not in body and "**bold****" not in body and "||" not in body and "~~" not in body
    assert body.count("\n") == len(body.splitlines()) - 1  # no stray carriage returns
    assert "\r" not in body
    assert sanitize_name("") == "Người dùng"


# ------------------------------------------------------------ birthday embed

def test_birthday_embed_single_and_multi():
    e = build_birthday_embed(["Bob"], wish="Happy Bob!", avatar_url="http://a/x.png", date_label="10/03/2026")
    assert e.title == "🎂 Chúc mừng sinh nhật Bob!"
    assert "Happy Bob!" in e.description and "🎉🎈🎁" in e.description
    assert e.thumbnail.url == "http://a/x.png"
    assert e.footer.text == "🎈 Beanie Bot • 10/03/2026"
    assert e.color == discord.Color.from_rgb(255, 105, 180)
    assert build_birthday_embed(["A", "B", "C"], wish="w").title == "🎂 Chúc mừng sinh nhật A, B và C!"
    many = build_birthday_embed([f"N{i}" for i in range(9)], wish="w").title
    assert "N4…" in many and "N5" not in many
    for emb in (e, build_birthday_embed(HOSTILE, wish="w")):
        assert "`" not in (emb.title + emb.description + emb.footer.text)
    assert "@everyone" not in build_birthday_embed(HOSTILE, wish="w").title


async def test_birthday_check_sends_content_mentions_and_users_only(storage, monkeypatch):
    storage.save_birthdays(GID, {"1": "10/03", "2": "10/03", "3": "11/03"})
    sent = []
    Clock(2026, 3, 10, 0, 5).install(monkeypatch, bd)
    f = make_birthday(storage, sent)
    f.bot.fetch_user = AsyncMock(side_effect=lambda uid: MagicMock(display_name=f"P{uid}", display_avatar=MagicMock(url=f"http://a/{uid}")))
    await f.birthday_check.coro(f)
    assert len(sent) == 1  # one message for the whole day-group
    kw = sent[0]
    assert kw["content"] == "<@1> <@2>"
    assert kw["embed"].title == "🎂 Chúc mừng sinh nhật P1 và P2!"
    assert "P1 và P2" in kw["embed"].description
    assert kw["embed"].thumbnail.url == "http://a/1"
    am = kw["allowed_mentions"]
    assert [u.id for u in am.users] == [1, 2] and am.roles is False and am.everyone is False
    assert storage.load_state(GID)["last_birthday_post_date"] == "2026-03-10"


# ------------------------------------------------------------ voice reset path

def _wire(f, channel):
    f.config.get_guild_config(GID).get_general_channel_id.return_value = 800
    f.bot.get_channel = lambda cid: channel if cid == 800 else None


async def test_monthly_reset_posts_shared_banner(storage, monkeypatch):
    Clock(2026, 6, 1, 0, 10).install(monkeypatch, vt)
    seed_stats(storage, {"1": 7200.0, "2": 3600.0})
    storage.save_state(GID, {"last_reset_month": 5, "last_reset_year": 2026})
    f = make_voice(storage)
    ch = MagicMock(send=AsyncMock())
    _wire(f, ch)
    await f.monthly_reset_check.coro(f)
    kw = ch.send.call_args.kwargs
    assert len(kw["embeds"]) <= 10 and "embed" not in kw
    assert "05/2026" in kw["embeds"][0].description
    assert "🥇 **User 1** — 2h 00m" in kw["embeds"][0].description
    assert kw["embeds"][-1].footer.text.startswith("Stats reset vào 01/06/2026 00:10")
    assert kw["allowed_mentions"].users is False and kw["allowed_mentions"].everyone is False


async def test_monthly_reset_survives_send_failure(storage, monkeypatch):
    Clock(2026, 6, 1, 0, 10).install(monkeypatch, vt)
    seed_stats(storage, {"1": 7200.0})
    storage.save_state(GID, {"last_reset_month": 5, "last_reset_year": 2026})
    f = make_voice(storage)
    ch = MagicMock(send=AsyncMock(side_effect=discord.HTTPException(MagicMock(status=400, reason="x"), "too big")))
    _wire(f, ch)
    await f.monthly_reset_check.coro(f)
    assert ch.send.await_count == 1
    assert storage.load_state(GID)["last_reset_month"] == 6
    assert storage.load_voice_stats(GID) == {"1": 0.0}
    assert storage.load_voice_stats_archive(GID, 2026, 5) == {"1": 7200.0}


async def test_force_reset_footer_and_bots_excluded(storage, monkeypatch):
    Clock(2026, 6, 15, 12, 0).install(monkeypatch, vt)
    storage.archive_voice_stats(GID, 2026, 5, {"1": 36000.0, "2": 18000.0})
    seed_stats(storage, {"1": 1800.0})
    f = make_voice(storage)
    ch = MagicMock(send=AsyncMock())
    _wire(f, ch)
    inter = _admin_interaction()
    humans = {1: MagicMock(display_name="Ann", bot=False, display_avatar=MagicMock(url="http://a/ann")),
              2: MagicMock(display_name="RoboBot", bot=True)}
    inter.guild.get_member = lambda i: humans.get(i)
    await f.admin_force_reset_cmd.callback(f, inter)
    kw = ch.send.call_args.kwargs
    d = kw["embeds"][0].description
    assert "05/2026" in d and "**Ann**" in d and "RoboBot" not in d
    assert kw["embeds"][0].thumbnail.url == "http://a/ann"
    assert kw["embeds"][-1].footer.text == "⚠️ MANUAL RESET bởi adm lúc 15/06/2026 12:00 (Giờ Việt Nam)"
    assert kw["allowed_mentions"].users is False


# ------------------------------------------------------------ patch notes

def test_patch_notes_valid():
    data = json.loads((ROOT / "patch_notes.json").read_text(encoding="utf-8"))
    assert data["version"] == "v3.0.1"
    assert data["color"] in {"blue", "gold", "red", "green", "purple", "orange"}
    fields = data["fields"]
    assert 1 <= len(fields) <= 9
    total = len(data["title"]) + len(data["footer"])
    for fld in fields:
        assert 0 < len(fld["name"]) <= 256 and 0 < len(fld["value"]) <= 1024
        assert isinstance(fld["inline"], bool)
        total += len(fld["name"]) + len(fld["value"])
    assert total <= 6000
    assert len(data["title"]) <= 256 and len(data["footer"]) <= 2048
    assert "`" not in json.dumps(data, ensure_ascii=False)
