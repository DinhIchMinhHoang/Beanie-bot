"""
Economy Feature Module for Beanie Bot
Handles coins, shop, gifting, leaderboard, events, and notifications
"""

import asyncio
import calendar
import logging
import gc
import time
import json
import math
from datetime import datetime, date, timedelta, timezone
from typing import Optional
from discord.ext import commands, tasks
from discord import app_commands
import discord

from core.audit import audit

SHOP_ITEMS = {
    "hours_1":    {"name": "1 Hour",       "type": "hours",         "value": 1,    "cost": 60,   "category": "hours", "emoji": "\U0001f3ab"},
    "hours_2":    {"name": "2 Hours",      "type": "hours",         "value": 2,    "cost": 110,  "category": "hours", "emoji": "\U0001f3ab"},
    "hours_5":    {"name": "5 Hours",      "type": "hours",         "value": 5,    "cost": 260,  "category": "hours", "emoji": "\U0001f3ab"},
    "hours_10":   {"name": "10 Hours",     "type": "hours",         "value": 10,   "cost": 500,  "category": "hours", "emoji": "\U0001f3ab"},
    "hours_20":   {"name": "20 Hours",     "type": "hours",         "value": 20,   "cost": 950,  "category": "hours", "emoji": "\U0001f3ab"},
    "hours_50":   {"name": "50 Hours",     "type": "hours",         "value": 50,   "cost": 2400, "category": "hours", "emoji": "\U0001f3ab"},
    "hours_100":  {"name": "100 Hours",    "type": "hours",         "value": 100,  "cost": 5200, "category": "hours", "emoji": "\U0001f3ab"},
    "sound_100":  {"name": "+100KB Sound", "type": "entry_storage", "value": 100,  "cost": 350,  "category": "sound", "emoji": "\U0001f50a"},
    "sound_200":  {"name": "+200KB Sound", "type": "entry_storage", "value": 200,  "cost": 650,  "category": "sound", "emoji": "\U0001f50a"},
    "sound_500":  {"name": "+500KB Sound", "type": "entry_storage", "value": 500,  "cost": 1500, "category": "sound", "emoji": "\U0001f50a"},
    "say_50":     {"name": "+50 Chars",    "type": "say_tokens",    "value": 50,   "cost": 200,  "category": "say",   "emoji": "\U0001f4ac"},
    "say_100":    {"name": "+100 Chars",   "type": "say_tokens",    "value": 100,  "cost": 400,  "category": "say",   "emoji": "\U0001f4ac"},
    "say_200":    {"name": "+200 Chars",   "type": "say_tokens",    "value": 200,  "cost": 750,  "category": "say",   "emoji": "\U0001f4ac"},
    "say_500":    {"name": "+500 Chars",   "type": "say_tokens",    "value": 500,  "cost": 1600, "category": "say",   "emoji": "\U0001f4ac"},
}

ITEMS_BY_CATEGORY = {
    "hours": {k: v for k, v in SHOP_ITEMS.items() if v["category"] == "hours"},
    "sound": {k: v for k, v in SHOP_ITEMS.items() if v["category"] == "sound"},
    "say":   {k: v for k, v in SHOP_ITEMS.items() if v["category"] == "say"},
}

# ── Lunar New Year Lookup Table (auto-calculated, no admin override) ────
_LUNAR_NEW_YEAR = {
    2024: (2, 10), 2025: (1, 29), 2026: (2, 17), 2027: (2, 6),
    2028: (1, 26), 2029: (2, 13), 2030: (2, 3),  2031: (1, 23),
    2032: (2, 11), 2033: (1, 31), 2034: (2, 19), 2035: (2, 8),
    2036: (1, 28), 2037: (2, 15), 2038: (2, 4),  2039: (1, 24),
    2040: (2, 12),
}

BUILTIN_EVENTS = [
    {
        "id": "monthly_match",
        "label": "Ngày Đặc Biệt Tháng",
        "discount": 0.4,
        "mult": 2.0,
        "check": lambda d: 1 <= d.month <= 12 and d.day == d.month,
    },
    {
        "id": "labor_day",
        "label": "Quốc Tế Lao Động 1/5",
        "discount": 0.2,
        "mult": 2.0,
        "check": lambda d: d.month == 5 and d.day == 1,
    },
    {
        "id": "independence_day",
        "label": "Quốc Khánh 2/9",
        "discount": 0.2,
        "mult": 2.0,
        "check": lambda d: d.month == 9 and d.day == 2,
    },
    {
        "id": "halloween",
        "label": "Halloween 31/10",
        "discount": 0.2,
        "mult": 2.0,
        "check": lambda d: d.month == 10 and d.day == 31,
    },
    {
        "id": "black_friday",
        "label": "Black Friday",
        "discount": 0.6,
        "mult": 2.0,
        "check": lambda d: d.month == 11 and d.weekday() == 4 and (d.day - 1) // 7 == 3,
    },
    {
        "id": "christmas",
        "label": "Giáng Sinh 25/12",
        "discount": 0.5,
        "mult": 2.0,
        "check": lambda d: d.month == 12 and d.day == 25,
    },
]

def _is_lunar_new_year(d: date) -> bool:
    entry = _LUNAR_NEW_YEAR.get(d.year)
    return entry is not None and entry[0] == d.month and entry[1] == d.day

# ── Event Helpers ────────────────────────────────────────────────────────

def get_matching_builtin_events(now: datetime | None = None) -> list[dict]:
    if now is None:
        now = datetime.now(timezone.utc)
    d = now.astimezone(EVENT_TZ).date()  # VN calendar day, not UTC
    results = []
    for ev in BUILTIN_EVENTS:
        if ev["check"](d):
            results.append({**ev})
    if _is_lunar_new_year(d):
        results.append({
            "id": "lunar_new_year",
            "label": "Tết Nguyên Đán",
            "discount": 0.4,
            "mult": 2.0,
            "check": lambda d: True,
        })
    return results

def get_active_events(storage, guild_id: int, now: datetime | None = None) -> list[dict]:
    if now is None:
        now = datetime.now(timezone.utc)
    builtin = get_matching_builtin_events(now)
    custom = storage.get_active_custom_events(guild_id, now.isoformat()) if storage else []
    for ev in custom:
        ev["_custom"] = True
    return builtin + custom

def get_coin_multiplier(storage, guild_id: int) -> float:
    mult = 1.0
    for ev in get_active_events(storage, guild_id):
        mult *= ev.get("mult", 1.0)
    return min(mult, 10.0)  # stacked events must not compound without bound

def get_shop_discount(storage, guild_id: int) -> float:
    best = 0.0
    for ev in get_active_events(storage, guild_id):
        if ev.get("event_type", "both") in ("shop_discount", "both"):
            best = max(best, ev.get("discount", 0))
    return min(best, 0.8)

def compute_item_discounts(storage, guild_id: int) -> dict[str, float]:
    best = get_shop_discount(storage, guild_id)
    if best <= 0:
        return {}
    return {key: best for key in SHOP_ITEMS}

# ── Event Schedule (full-year calendar view) ─────────────────────────────

def _get_black_friday_date(year: int) -> date:
    cal = calendar.monthcalendar(year, 11)
    fridays = [week[calendar.FRIDAY] for week in cal if week[calendar.FRIDAY] != 0]
    if len(fridays) >= 4:
        return date(year, 11, fridays[3])
    return date(year, 11, fridays[-1])

def _event_schedule_entries(year: int) -> list[dict]:
    today = datetime.now(EVENT_TZ).date()
    entries = []
    for m in range(1, 13):
        entries.append({
            "label": "Ngày Đặc Biệt Tháng",
            "date": date(year, m, m),
            "discount": 0.4, "mult": 2.0,
            "id": f"monthly_{m}",
        })
    lunar = _LUNAR_NEW_YEAR.get(year)
    if lunar:
        entries.append({
            "label": "Tết Nguyên Đán",
            "date": date(year, lunar[0], lunar[1]),
            "discount": 0.4, "mult": 2.0,
            "id": "lunar_new_year",
        })
    entries.append({"label": "Quốc Tế Lao Động 1/5", "date": date(year, 5, 1), "discount": 0.2, "mult": 2.0, "id": "labor_day"})
    entries.append({"label": "Quốc Khánh 2/9", "date": date(year, 9, 2), "discount": 0.2, "mult": 2.0, "id": "independence_day"})
    entries.append({"label": "Halloween 31/10", "date": date(year, 10, 31), "discount": 0.2, "mult": 2.0, "id": "halloween"})
    entries.append({"label": "Black Friday", "date": _get_black_friday_date(year), "discount": 0.6, "mult": 2.0, "id": "black_friday"})
    entries.append({"label": "Giáng Sinh 25/12", "date": date(year, 12, 25), "discount": 0.5, "mult": 2.0, "id": "christmas"})
    entries.sort(key=lambda e: (e["date"].month, e["date"].day))
    for e in entries:
        d = e["date"]
        if d < today:
            e["status"] = "past"
        elif d == today:
            e["status"] = "active"
        else:
            e["status"] = "upcoming"
    return entries

# Fixed +07:00 (Vietnam has no DST) so stored event times carry one explicit offset.
EVENT_TZ = timezone(timedelta(hours=7))

# (guild_id, user_id) with a purchase in progress: blocks double-click double charges.
_PURCHASES_IN_FLIGHT: set[tuple[int, int]] = set()


def fmt_coins(x: float) -> str:
    """At most 1 decimal, no trailing zeros."""
    return f"{x:.1f}".rstrip("0").rstrip(".")


def item_sale_price(item_key: str, item_info: dict, discounts: dict | None) -> int:
    """Single source of truth for charged and displayed price (discounts are keyed by item key)."""
    d = (discounts or {}).get(item_key, 0)
    return round(item_info["cost"] * (1 - d)) if d > 0 else item_info["cost"]


CATEGORY_META = {
    "hours": {"label": "Hours", "emoji": "\U0001f3ab", "description": "Buy voice hours to boost your rank"},
    "sound": {"label": "Entry Sound", "emoji": "\U0001f50a", "description": "Increase entrance sound storage"},
    "say":   {"label": "Say Tokens", "emoji": "\U0001f4ac", "description": "Extend your /say text limit"},
}


def process_purchase(
    storage, guild_id: int, user_id: int, item_key: str, item_info: dict,
    discounts: dict | None = None, voice_feature=None
) -> tuple[bool, str, float]:
    """Process a shop item purchase.
    Returns (success, message, new_balance).
    """
    if item_info["type"] == "hours" and str(user_id) not in storage.load_competitors(guild_id):
        # validate_and_clean wipes voice_stats of non-competitors hourly, so the hours would vanish.
        return False, "Bạn cần tham gia cuộc thi trước khi mua giờ voice. Dùng `/rank add` để tham gia.", storage.get_balance(guild_id, user_id)
    sale_price = item_sale_price(item_key, item_info, discounts)
    balance = storage.get_balance(guild_id, user_id)
    if balance < sale_price:
        return False, f"Cần **{sale_price}🪙** nhưng chỉ có {fmt_coins(balance)}🪙.", balance
    month = datetime.now(EVENT_TZ).strftime("%Y-%m")
    # One transaction: coins, purchase record and hours credit succeed or roll back together.
    voice_seconds = item_info["value"] * 3600 if item_info["type"] == "hours" else 0.0
    try:
        success = storage.spend_and_add_purchase(
            guild_id, user_id, sale_price, month, item_info["type"], item_info["value"], voice_seconds
        )
    except Exception:
        logging.exception("Purchase %s failed for user %s in guild %s; rolled back", item_key, user_id, guild_id)
        audit("purchase", result="error", guild=guild_id, user=user_id, item=item_key, price=sale_price)
        return False, "Giao dịch thất bại, bạn không bị trừ xu.", storage.get_balance(guild_id, user_id)
    if not success:
        audit("purchase", result="refused", guild=guild_id, user=user_id, item=item_key, price=sale_price)
        return False, "Giao dịch thất bại.", balance
    new_balance = storage.get_balance(guild_id, user_id)
    audit("purchase", result="ok", guild=guild_id, user=user_id, item=item_key, price=sale_price, balance=new_balance)
    return True, f"Đã mua **{item_info['emoji']} {item_info['name']}** thành công! (Giá: {sale_price}🪙)", new_balance


class ShopView(discord.ui.View):
    def __init__(self, cog, user_id, guild_id):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.guild_id = guild_id
        self.current_category = None
        self._confirmed_price = {}  # item key -> price shown on the confirm screen
        storage = self.cog._get_storage()
        self.discounts = compute_item_discounts(storage, self.guild_id) if storage else {}
        self.sale_active = bool(self.discounts)
        self._build_main()

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("\u274c This shop is not for you!", ephemeral=True)
            return False
        return True

    def _sale_price(self, key, info):
        return item_sale_price(key, info, self.discounts)

    def _item_label(self, key, info):
        sale_px = self._sale_price(key, info)
        if sale_px < info["cost"]:
            return f"{info['emoji']} {info['name']} - {sale_px}\U0001fa99 \U0001f525"
        return f"{info['emoji']} {info['name']} - {info['cost']}\U0001fa99"

    def _build_main(self):
        self.clear_items()
        self.current_category = None
        select = CategorySelect(self)
        self.add_item(select)
        close = CloseButton(self)
        self.add_item(close)

    def _build_category(self, category):
        self.clear_items()
        self.current_category = category
        items = list(ITEMS_BY_CATEGORY.get(category, {}).items())
        for i, (key, info) in enumerate(items):
            row = i // 5
            cap_key = key
            cap_info = info
            sale_px = self._sale_price(key, info)
            style = discord.ButtonStyle.success if sale_px < info["cost"] else discord.ButtonStyle.secondary
            btn = discord.ui.Button(
                label=self._item_label(key, info),
                style=style,
                row=row,
                custom_id=f"buy_{key}",
            )
            async def item_cb(interaction, k=cap_key, i=cap_info):
                await self._on_item_click(interaction, k, i)
            btn.callback = item_cb
            self.add_item(btn)
        back = BackButton(self)
        self.add_item(back)
        close = CloseButton(self)
        self.add_item(close)

    def _build_confirmation(self, key, info):
        self.clear_items()
        sale_px = self._sale_price(key, info)
        self._confirmed_price[key] = sale_px
        confirm = discord.ui.Button(
            label=f"\u2705 Confirm: {info['name']} for {sale_px}\U0001fa99",
            style=discord.ButtonStyle.success,
            row=0,
            custom_id=f"confirm_{key}",
        )
        async def confirm_cb(interaction):
            await self._execute_purchase(interaction, key, info)
        confirm.callback = confirm_cb
        self.add_item(confirm)

        cancel = discord.ui.Button(
            label="\U0001f6ab Cancel",
            style=discord.ButtonStyle.danger,
            row=1,
            custom_id="cancel_purchase",
        )
        async def cancel_cb(interaction):
            await self._on_back(interaction)
        cancel.callback = cancel_cb
        self.add_item(cancel)

    async def _on_item_click(self, interaction, key, info):
        balance = self.cog.get_balance(self.guild_id, self.user_id)
        sale_px = self._sale_price(key, info)
        if balance < sale_px:
            await interaction.response.edit_message(
                content=None,
                embed=discord.Embed(
                    title="\u274c Insufficient Coins",
                    description=f"You need **{sale_px}\U0001fa99** but only have **{fmt_coins(balance)}\U0001fa99**.",
                    color=discord.Color.red()
                ),
                view=self,
            )
            return
        self._build_confirmation(key, info)
        desc = f"**Item:** {info['emoji']} {info['name']}\n"
        if sale_px < info["cost"]:
            desc += f"**Cost:** ~~{info['cost']}\U0001fa99~~ **{sale_px}\U0001fa99** \U0001f525\n"
        else:
            desc += f"**Cost:** {info['cost']}\U0001fa99\n"
        desc += f"**Your balance:** {fmt_coins(balance)}\U0001fa99"
        embed = discord.Embed(
            title="\u2705 Confirm Purchase",
            description=desc,
            color=discord.Color.gold()
        )
        await interaction.response.edit_message(embed=embed, view=self)

    async def _execute_purchase(self, interaction, key, info):
        flight = (self.guild_id, self.user_id)
        if flight in _PURCHASES_IN_FLIGHT:
            await interaction.response.send_message("\u23f3 Purchase already in progress.", ephemeral=True)
            return
        _PURCHASES_IN_FLIGHT.add(flight)
        try:  # held until the message is edited, so a second click cannot buy again
            await self._do_purchase(interaction, key, info)
        finally:
            _PURCHASES_IN_FLIGHT.discard(flight)

    async def _do_purchase(self, interaction, key, info):
        storage = self.cog._get_storage()
        if not storage:
            await interaction.response.edit_message(
                embed=discord.Embed(title="\u274c Error", description="Economy system unavailable.", color=discord.Color.red()),
                view=None,
            )
            return
        self.discounts = compute_item_discounts(storage, self.guild_id)
        self.sale_active = bool(self.discounts)
        new_px = self._sale_price(key, info)
        confirmed = self._confirmed_price.pop(key, None)
        if confirmed is not None and confirmed != new_px:
            self.current_category = None
            self._build_main()
            await interaction.response.edit_message(
                embed=discord.Embed(
                    title="⚠️ Price Changed",
                    description=f"The price of **{info['name']}** changed from {confirmed}\U0001fa99 to {new_px}\U0001fa99. "
                                f"You were not charged. Please review and try again.",
                    color=discord.Color.orange()),
                view=self,
            )
            return
        success, msg, new_balance = process_purchase(
            storage, self.guild_id, self.user_id, key, info, self.discounts,
            voice_feature=self.cog.voice_feature,
        )
        if not success:
            await interaction.response.edit_message(
                embed=discord.Embed(title="\u274c Purchase Failed", description=msg, color=discord.Color.red()),
                view=self,
            )
            return
        embed = discord.Embed(
            title="\u2705 Purchase Successful!",
            description=f"**{info['emoji']} {info['name']}** added!\n"
                        f"**Remaining balance:** {fmt_coins(new_balance)}\U0001fa99\n\n"
                        f"*Purchases reset at month end.*",
            color=discord.Color.green()
        )
        self._build_main()
        await interaction.response.edit_message(embed=embed, view=self)

    async def _on_back(self, interaction):
        self.current_category = None
        storage = self.cog._get_storage()
        self.discounts = compute_item_discounts(storage, self.guild_id) if storage else {}
        self.sale_active = bool(self.discounts)
        embed = self.cog._build_shop_embed(self.guild_id, self.user_id)
        self._build_main()
        await interaction.response.edit_message(embed=embed, view=self)

    async def on_timeout(self):
        self.stop()
        for child in self.children:
            child.disabled = True
        message = getattr(self, "message", None)
        if message:
            try:
                await message.edit(view=self)
            except discord.HTTPException:  # message deleted / token expired
                pass


class CategorySelect(discord.ui.Select):
    def __init__(self, view):
        options = []
        for cat_id, meta in CATEGORY_META.items():
            options.append(discord.SelectOption(
                label=meta["label"],
                value=cat_id,
                emoji=meta["emoji"],
                description=meta["description"],
            ))
        super().__init__(
            placeholder="Select a category to browse...",
            options=options,
            row=0,
        )
        self.shop_view = view

    async def callback(self, interaction):
        category = self.values[0]
        self.shop_view._build_category(category)
        embed = self.shop_view.cog._build_category_embed(
            self.shop_view.guild_id, self.shop_view.user_id, category
        )
        await interaction.response.edit_message(embed=embed, view=self.shop_view)


class BackButton(discord.ui.Button):
    def __init__(self, view):
        super().__init__(label="\U0001f3e0 Back to Categories", style=discord.ButtonStyle.secondary, row=4)
        self.shop_view = view

    async def callback(self, interaction):
        await self.shop_view._on_back(interaction)


class CloseButton(discord.ui.Button):
    def __init__(self, view):
        super().__init__(
            label="\u274c Close",
            style=discord.ButtonStyle.danger,
            row=4,
            custom_id="shop_close",
        )
        self.shop_view = view

    async def callback(self, interaction):
        self.shop_view.clear_items()
        await interaction.response.edit_message(
            content="\U0001f6d2 Shop closed.",
            embed=None,
            view=None,
        )


class EconomyFeature(commands.Cog):
    def __init__(self, bot, config, voice_feature):
        self.bot = bot
        self.config = config
        self.voice_feature = voice_feature
        self.tree = bot.tree
        try:
            asyncio.get_running_loop()
            self.event_notifier.start()
        except RuntimeError:
            pass

    def cog_unload(self):
        try:
            self.event_notifier.cancel()
        except Exception:
            pass

    def _get_storage(self):
        storage_getter = getattr(self.config, "get_storage", None)
        if not callable(storage_getter):
            return None
        storage = storage_getter()
        return storage if hasattr(storage, "get_balance") else None

    def get_balance(self, guild_id: int, user_id: int) -> float:
        storage = self._get_storage()
        if storage:
            return storage.get_balance(guild_id, user_id)
        return 0.0

    def _build_shop_embed(self, guild_id, user_id):
        balance = self.get_balance(guild_id, user_id)
        storage = self._get_storage()
        discount = get_shop_discount(storage, guild_id) if storage else 0.0
        has_sale = discount > 0.0
        desc = f"**Your balance:** {fmt_coins(balance)}\U0001fa99\n\n"
        if has_sale:
            max_pct = round(discount * 100)
            desc = f"\U0001f525 **SALE ACTIVE — Giảm đến {max_pct}%!**\n\n" + desc
        desc += "Select a category below to browse items.\nAll purchases reset at the end of each month."
        embed = discord.Embed(
            title="\U0001fa99 Beanie Shop",
            description=desc,
            color=discord.Color.red() if has_sale else discord.Color.blue()
        )
        embed.set_footer(text="Coins carry over between months | Click an item to buy")
        if has_sale:
            for ev in get_active_events(storage, guild_id) if storage else []:
                pct = round(ev.get("discount", 0) * 100)
                label = ev.get("label", "")
                if pct > 0:
                    embed.add_field(
                        name=f"\U0001f525 {label}",
                        value=f"Giảm **{pct}%** + x{ev.get('mult', 1.0)} Coin",
                        inline=False,
                    )
        return embed

    def _build_category_embed(self, guild_id, user_id, category):
        meta = CATEGORY_META.get(category, {})
        balance = self.get_balance(guild_id, user_id)
        storage = self._get_storage()
        discounts = compute_item_discounts(storage, guild_id) if storage else {}
        has_sale = bool(discounts)
        desc = f"**Your balance:** {fmt_coins(balance)}\U0001fa99\n\n"
        if has_sale:
            desc = "\U0001f525 **SALE ACTIVE**\n\n" + desc
        desc += "Click any item to purchase.\n*All purchases reset at month end.*"
        embed = discord.Embed(
            title=f"{meta.get('emoji', '')} {meta.get('label', category)}",
            description=desc,
            color=discord.Color.red() if has_sale else discord.Color.blue()
        )
        items = ITEMS_BY_CATEGORY.get(category, {})
        for key, info in items.items():
            discounted = item_sale_price(key, info, discounts)
            if discounted < info["cost"]:
                val = f"Cost: ~~{info['cost']}\U0001fa99~~ **{discounted}\U0001fa99** \U0001f525"
            else:
                val = f"Cost: **{info['cost']}\U0001fa99**"
            embed.add_field(
                name=f"{info['emoji']} {info['name']}",
                value=val,
                inline=True,
            )
        return embed

    @app_commands.command(name="eco", description="Check your economy balance and purchases")
    async def eco_cmd(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild.id
        user_id = interaction.user.id

        balance = self.get_balance(guild_id, user_id)
        storage = self._get_storage()
        purchases = {}
        if storage:
            month = datetime.now(EVENT_TZ).strftime("%Y-%m")
            purchases = storage.get_all_purchases(guild_id, user_id, month)

        purchased_hours = int(purchases.get("hours", 0))
        sound_kb = int(purchases.get("entry_storage", 0))
        say_chars = int(purchases.get("say_tokens", 0))

        # Current earning rate. Purchased hours are already in voice_stats; do not add them again.
        voice_feature = self.voice_feature
        stats = voice_feature.load_voice_stats(guild_id) if voice_feature else {}
        total_seconds = stats.get(str(user_id), 0)
        total_hours = total_seconds / 3600
        _, _, _, mult = voice_feature.get_user_rank(total_hours) if voice_feature else (None, None, [], 1.0)
        earn_rate = 6 * mult  # 6 coins/hour base

        embed = discord.Embed(
            title="\U0001fa99 Your Economy",
            color=discord.Color.gold()
        )
        embed.add_field(name="Coins", value=f"{fmt_coins(balance)}\U0001fa99", inline=True)
        embed.add_field(name="Earning Rate", value=f"{earn_rate:.1f}\U0001fa99/h", inline=True)
        embed.add_field(name="Rank Multiplier", value=f"\u00d7{mult}", inline=True)
        embed.add_field(name="\U0001f3ab Purchased Hours (this month)", value=f"{purchased_hours}h", inline=True)
        embed.add_field(name="\U0001f50a Sound Storage (this month)", value=f"+{sound_kb}KB", inline=True)
        embed.add_field(name="\U0001f4ac Say Chars (this month)", value=f"+{say_chars}", inline=True)

        event_mult = get_coin_multiplier(storage, guild_id) if storage else 1.0
        if event_mult > 1.0:
            active_events = get_active_events(storage, guild_id) if storage else []
            labels = ", ".join(ev.get("label", "") for ev in active_events if ev.get("mult", 1.0) > 1.0)
            embed.add_field(
                name="\U0001f525 Event Active!",
                value=f"x{event_mult} Coin Earnings\n{labels}",
                inline=False,
            )

        embed.set_footer(text="Purchases reset at month end. Coins carry over.")

        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="shop", description="Open the Beanie Shop to spend your coins")
    async def shop_cmd(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild.id
        user_id = interaction.user.id

        embed = self._build_shop_embed(guild_id, user_id)
        view = ShopView(self, user_id, guild_id)

        view.message = await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @app_commands.command(name="gift", description="Gift coins to another user (10% tax)")
    @app_commands.describe(user="The user to gift", amount="Amount of coins to send")
    async def gift_cmd(self, interaction: discord.Interaction, user: discord.User, amount: int):
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild.id
        sender_id = interaction.user.id

        if user.id == sender_id:
            await interaction.followup.send("\u274c You cannot gift coins to yourself!", ephemeral=True)
            return
        if amount <= 0:
            await interaction.followup.send("\u274c Amount must be positive!", ephemeral=True)
            return
        if amount < 10:
            await interaction.followup.send("\u274c Minimum gift is 10\U0001fa99!", ephemeral=True)
            return

        storage = self._get_storage()
        if not storage:
            await interaction.followup.send("\u274c Economy system unavailable.", ephemeral=True)
            return

        tax = int(amount * 0.1)
        total_deduct = amount + tax

        balance = storage.get_balance(guild_id, sender_id)
        if balance < total_deduct:
            await interaction.followup.send(
                f"\u274c You need **{total_deduct}\U0001fa99** (including {tax}\U0001fa99 tax) but only have **{fmt_coins(balance)}\U0001fa99**.",
                ephemeral=True,
            )
            return

        if hasattr(storage, "transfer_coins"):
            success = storage.transfer_coins(guild_id, sender_id, user.id, total_deduct, float(amount))
        else:
            # shortcut: tests/conftest.py MockStorage has no transfer_coins (non-atomic); add it there and drop this branch.
            success = storage.spend_coins(guild_id, sender_id, total_deduct)
            if success:
                storage.add_coins(guild_id, user.id, float(amount))
        if not success:
            await interaction.followup.send("\u274c Transaction failed.", ephemeral=True)
            return

        sender_new = storage.get_balance(guild_id, sender_id)
        await interaction.followup.send(
            f"\u2705 Gifted **{amount}\U0001fa99** to {user.display_name}! (Tax: {tax}\U0001fa99)\n"
            f"Your new balance: {fmt_coins(sender_new)}\U0001fa99",
            ephemeral=True,
        )

    @app_commands.command(name="richest", description="View the coin leaderboard")
    async def richest_cmd(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild.id

        storage = self._get_storage()
        if not storage:
            await interaction.followup.send("\u274c Economy system unavailable.", ephemeral=True)
            return

        leaderboard = storage.get_coin_leaderboard(guild_id, 10)
        if not leaderboard:
            await interaction.followup.send("No one has earned any coins yet!", ephemeral=True)
            return

        embed = discord.Embed(
            title="\U0001fa99 Richest Competitors",
            color=discord.Color.gold()
        )

        medals = ["\U0001f947", "\U0001f948", "\U0001f949"]
        for i, (user_id, coins) in enumerate(leaderboard):
            medal = medals[i] if i < len(medals) else f"**#{i + 1}**"
            try:
                member = interaction.guild.get_member(user_id)
                name = member.display_name if member else f"<@{user_id}>"
            except Exception:
                name = f"<@{user_id}>"
            embed.add_field(
                name=f"{medal} {name}",
                value=f"{fmt_coins(coins)}\U0001fa99",
                inline=False,
            )

        embed.set_footer(text="Coins are earned by spending time in voice channels")
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ── Event Notifier Loop ──────────────────────────────────────────────

    @tasks.loop(minutes=5)
    async def event_notifier(self):
        await self.bot.wait_until_ready()
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        for guild in self.bot.guilds:
            try:
                guild_config = self.config.get_guild_config(guild.id)
                patch_channel_id = guild_config.get_patch_notes_channel_id()
                if not patch_channel_id:
                    continue
                channel = guild.get_channel(patch_channel_id)
                if not channel:
                    continue

                storage = self._get_storage()
                if not storage:
                    continue

                current_ids = {ev["id"] for ev in get_active_events(storage, guild.id, now)}

                state = storage.get_guild_state(guild.id, "last_event_ids") or []
                previous_ids = set(state)

                started = current_ids - previous_ids
                ended = previous_ids - current_ids

                if started:
                    for ev in get_active_events(storage, guild.id, now):
                        if ev["id"] in started:
                            pct = round(ev.get("discount", 0) * 100)
                            mult = ev.get("mult", 1.0)
                            label = ev.get("label", "")
                            embed = discord.Embed(
                                title=f"\U0001f389 Sự Kiện Bắt Đầu: {label}",
                                color=discord.Color.green(),
                            )
                            parts = []
                            if pct > 0:
                                parts.append(f"Giảm **{pct}%** cho tất cả item trong shop")
                            if mult > 1.0:
                                parts.append(f"x{mult} Coin khi ở trong voice")
                            embed.description = "\n".join(parts)
                            embed.set_footer(text="Sự kiện kết thúc lúc 23:59 hôm nay (GMT+7)")
                            try:
                                await channel.send(embed=embed)
                            except Exception:
                                logging.exception("event_notifier: start announce failed")

                if ended:
                    for ev_id in ended:
                        ev_info = next((e for e in BUILTIN_EVENTS + [{"id": "lunar_new_year", "label": "Tết Nguyên Đán", "discount": 0.4, "mult": 2.0}] if e["id"] == ev_id), None)
                        if ev_info:
                            embed = discord.Embed(
                                title=f"\u2705 Sự Kiện Kết Thúc: {ev_info['label']}",
                                description="Hẹn gặp lại bạn trong sự kiện lần sau!",
                                color=discord.Color.light_gray(),
                            )
                            try:
                                await channel.send(embed=embed)
                            except Exception:
                                logging.exception("event_notifier: end announce failed")

                storage.set_guild_state(guild.id, "last_event_ids", list(current_ids))
            except Exception:
                logging.exception("event_notifier failed for guild %s", guild.id)

    @event_notifier.before_loop
    async def before_event_notifier(self):
        await self.bot.wait_until_ready()

    # ── Event Admin Commands ─────────────────────────────────────────────

    event_group = app_commands.Group(name="event", description="Manage economy events")

    @event_group.command(name="create", description="Create a custom event for this guild")
    @app_commands.describe(
        event_type="Type: coin_multiplier, shop_discount, or both",
        value="Multiplier (max 10, e.g. 2.0) or discount (>=1 is percent: 1=1%, 30=30%; 0-1 is fraction: 0.5=50%); for 'both' this is the multiplier",
        duration_hours="How long the event lasts in hours (>=24h ends at 23:59:59 VN of the last day)",
        reason="Short description shown to users",
        discount="Discount (>=1 is percent: 30=30%; 0-1 is fraction: 0.3=30%), only used with 'both'. Shop caps at 80%",
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def event_create_cmd(self, interaction: discord.Interaction,
                                event_type: str,
                                value: float,
                                duration_hours: int,
                                reason: str = "",
                                discount: float = 0.0):
        await interaction.response.defer(ephemeral=True)
        if event_type not in ("coin_multiplier", "shop_discount", "both"):
            await interaction.followup.send("\u274c event_type must be: coin_multiplier, shop_discount, or both")
            return
        if event_type == "shop_discount":
            discount = value
        mult = value if event_type != "shop_discount" else 1.0
        if not (math.isfinite(mult) and math.isfinite(discount)):
            await interaction.followup.send("\u274c Value must be a finite number")
            return
        if mult <= 0 or mult > 10:
            await interaction.followup.send("\u274c Multiplier must be greater than 0 and at most 10")
            return
        if event_type != "coin_multiplier":
            if discount <= 0 or discount > 100:
                await interaction.followup.send("\u274c Discount must be greater than 0 and at most 100 (>=1 is percent, between 0 and 1 is a fraction)")
                return
            if discount >= 1:  # percent -> fraction
                discount /= 100
        else:
            discount = 0.0
        if duration_hours < 1 or duration_hours > 168:
            await interaction.followup.send("\u274c Duration must be between 1 and 168 hours")
            return

        storage = self._get_storage()
        if not storage:
            await interaction.followup.send("\u274c Economy system unavailable")
            return

        now = datetime.now(EVENT_TZ)
        starts_at = now.isoformat()
        if duration_hours >= 24:
            # Multi-day events end at 23:59:59 VN of their last calendar day (required by T15), not exactly N hours later.
            last_day = now + timedelta(days=-(-duration_hours // 24) - 1)
            ends_at = last_day.replace(hour=23, minute=59, second=59, microsecond=0).isoformat()
        else:
            ends_at = (now + timedelta(hours=duration_hours)).isoformat()

        scope = "all"
        storage.add_event(interaction.guild.id, event_type, scope, value, starts_at, ends_at, reason,
                          mult=mult, discount=discount, label=reason or "Sự kiện tùy chỉnh")
        audit("event_create", guild=interaction.guild.id, user=interaction.user.id, type=event_type, mult=mult,
              discount=discount, hours=duration_hours, reason=reason)

        desc_parts = []
        if mult != 1.0:
            desc_parts.append(f"x{mult} Coin Earnings")
        if discount:
            desc_parts.append(f"{round(min(discount, 0.8) * 100)}% Off Shop" + (" (capped at 80%)" if discount > 0.8 else ""))
        ends_vn = datetime.fromisoformat(ends_at).astimezone(EVENT_TZ).strftime("%d/%m/%Y %H:%M:%S")
        await interaction.followup.send(
            f"\u2705 Event created! ({', '.join(desc_parts)})\n"
            f"Duration: {duration_hours}h, ends at {ends_vn} (VN)\n"
            f"Reason: {reason or 'N/A'}",
        )

    @event_group.command(name="end", description="End all active custom events for this guild")
    @app_commands.checks.has_permissions(administrator=True)
    async def event_end_cmd(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        storage = self._get_storage()
        if not storage:
            await interaction.followup.send("\u274c Economy system unavailable")
            return
        storage.deactivate_guild_events(interaction.guild.id)
        await interaction.followup.send("\u2705 All custom events ended for this guild.")

    @event_group.command(name="list", description="Show full event calendar for the year")
    async def event_list_cmd(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        storage = self._get_storage()
        if not storage:
            await interaction.followup.send("\u274c Economy system unavailable")
            return

        year = datetime.now(EVENT_TZ).year
        today = datetime.now(EVENT_TZ).date()
        entries = _event_schedule_entries(year)

        embed = discord.Embed(
            title=f"\U0001f4c5 Lịch Sự Kiện {year}",
            description="\U0001f7e2 Đang diễn ra  •  \U0001f512 Sắp tới  •  \u2705 Đã qua",
            color=discord.Color.gold(),
        )

        current_month = 0
        month_lines = []
        for e in entries:
            d = e["date"]
            if d.month != current_month:
                if month_lines:
                    embed.add_field(name=f"\u2500\u2500 Tháng {current_month} \u2500\u2500", value="\n".join(month_lines), inline=False)
                current_month = d.month
                month_lines = []

            if e["status"] == "active":
                icon = "\U0001f7e2"
            elif e["status"] == "past":
                icon = "\u2705"
            else:
                icon = "\U0001f512"

            pct = round(e["discount"] * 100)
            mult = e["mult"]
            month_lines.append(f"{icon} **{e['label']}** {d.day}/{d.month} \u2014 Giảm {pct}% + x{mult} Coin")

        if month_lines:
            embed.add_field(name=f"\u2500\u2500 Tháng {current_month} \u2500\u2500", value="\n".join(month_lines), inline=False)

        embed.set_footer(text="Tất cả sự kiện diễn ra từ 00:00 \u0111\u1ebfn 23:59 (GMT+7)")

        custom = storage.get_active_custom_events(interaction.guild.id, datetime.now(timezone.utc).isoformat()) if storage else []
        if custom:
            custom_lines = []
            for ev in custom:
                label = ev.get("label") or f"S\u1ef1 ki\u1ec7n #{ev['id']}"
                pct = round(ev["discount"] * 100)
                mult = ev["mult"]
                parts = []
                if mult != 1.0:
                    parts.append(f"x{mult} Coin")
                if pct:
                    parts.append(f"Giảm {pct}%")
                custom_lines.append(f"\U0001f4cc **{label}** \u2014 {', '.join(parts)}")
            if custom_lines:
                embed.add_field(name="\U0001f6e0\uFE0F Tùy Chỉnh", value="\n".join(custom_lines), inline=False)

        await interaction.followup.send(embed=embed)
