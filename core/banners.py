"""Embed banners (Hall of Fame, birthday). Pure functions, no I/O, no code font anywhere."""

import math
import re

import discord

NAME_MAX = 32
RANK_MAX = 24
MAX_LISTED = 50          # users shown in the Hall of Fame, the rest collapse into "… và N người khác"
FIRST_PAGE_RANKS = 7     # ranks 4..10 live in the banner embed
PAGE_SIZE = 30           # ranks per continuation embed
MAX_BIRTHDAY_NAMES = 5
DIVIDER = "━" * 18
MEDALS = ("🥇", "🥈", "🥉")

_STRIP = re.compile(r"[*_~|>`<\[\]\\]")
_WS = re.compile(r"\s+")


def sanitize_name(name, limit: int = NAME_MAX) -> str:
    """Make a user-controlled string safe for embed text: no markdown, mentions or links."""
    text = _WS.sub(" ", str(name if name is not None else "")).strip()
    text = _STRIP.sub("", text)
    text = text.replace("@", "@​").replace("](", "] (")
    text = text[:limit].strip()
    return text or "Người dùng"


def format_duration(hours) -> str:
    """12.09 -> '12h 05m'. Zero, negative, nan and inf give '0h 00m'."""
    try:
        h = float(hours)
    except (TypeError, ValueError):
        return "0h 00m"
    if not math.isfinite(h) or h <= 0:
        return "0h 00m"
    minutes = int(min(h, 999_999) * 60)
    return f"{minutes // 60}h {minutes % 60:02d}m"


def join_names(names, cap: int = MAX_BIRTHDAY_NAMES) -> str:
    """'A', 'A và B', 'A, B và C'; more than cap names end with '…'."""
    clean = [sanitize_name(n) for n in names]
    if len(clean) > cap:
        return ", ".join(clean[:cap]) + "…"
    if len(clean) <= 1:
        return "".join(clean)
    return ", ".join(clean[:-1]) + " và " + clean[-1]


def build_hall_of_fame_embeds(entries, *, period_label, footer, thumbnail_url=None):
    """entries: [{display_name, hours, rank_name}] sorted desc. Returns 1..3 embeds, no fields."""
    gold = discord.Color.gold()
    if not entries:
        embed = discord.Embed(
            title="🏆 HỘI ĐƯỜNG DANH VỌNG",
            description=f"✨ Tháng {period_label} ✨\n{DIVIDER}\n\nChưa có ai trong bảng xếp hạng tháng này.",
            color=gold,
        )
        embed.set_footer(text=footer)
        return [embed]

    shown = entries[:MAX_LISTED]
    extra = len(entries) - len(shown)

    def detail(e):
        return f"{format_duration(e.get('hours'))} · {sanitize_name(e.get('rank_name', ''), RANK_MAX)}"

    head = [
        f"✨ Tháng {period_label} ✨",
        "Chúc mừng những chiến binh đã cống hiến thời gian cho server!",
        DIVIDER,
        "",
    ]
    head += [f"{MEDALS[i]} **{sanitize_name(e.get('display_name'))}** — {detail(e)}" for i, e in enumerate(shown[:3])]
    rest = [
        f"**{i}.** {sanitize_name(e.get('display_name'))} — {detail(e)}"
        for i, e in enumerate(shown[3:], start=4)
    ]

    pages = [rest[:FIRST_PAGE_RANKS]]
    tail = rest[FIRST_PAGE_RANKS:]
    pages += [tail[i:i + PAGE_SIZE] for i in range(0, len(tail), PAGE_SIZE)]

    embeds = []
    start = 4
    for n, lines in enumerate(pages):
        body = list(lines)
        if n == len(pages) - 1 and extra:
            body += ["", f"… và {extra} người khác"]
        if n == 0:
            desc = "\n".join(head + (["", "**Các hạng tiếp theo**"] + body if body else []))
            embed = discord.Embed(title="🏆 HỘI ĐƯỜNG DANH VỌNG", description=desc, color=gold)
            if thumbnail_url:
                embed.set_thumbnail(url=thumbnail_url)
        else:
            embed = discord.Embed(
                title=f"🏆 Hạng {start}–{start + len(lines) - 1}", description="\n".join(body), color=gold
            )
        start += len(lines)
        embeds.append(embed)
    embeds[-1].set_footer(text=footer)
    return embeds


def build_birthday_embed(names, *, wish, avatar_url=None, date_label=None) -> discord.Embed:
    embed = discord.Embed(
        title=f"🎂 Chúc mừng sinh nhật {join_names(names)}!",
        description=f"{str(wish)[:3800]}\n\n🎉🎈🎁",
        color=discord.Color.from_rgb(255, 105, 180),
    )
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)
    embed.set_footer(text="🎈 Beanie Bot" + (f" • {date_label}" if date_label else ""))
    return embed
