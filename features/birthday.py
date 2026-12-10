"""
Birthday Feature Module
Handles birthday management and automatic birthday notifications.
"""

import discord
from discord.ext import commands, tasks
from discord import app_commands
import asyncio
import logging
import gc
import random
from datetime import datetime

# Import validation and permission utilities
from core.validation import Validator
from core.banners import build_birthday_embed, join_names
from core.permissions import admin_only


class BirthdayFeature(commands.Cog):
    """Feature for tracking and celebrating user birthdays."""
    
    def __init__(self, bot, config):
        self.bot = bot
        self.config = config
        self.last_birthday_check = None  # legacy, unused: the real marker is persisted in guild_state

        # Start the birthday checking task
        self.birthday_check.start()
        logging.info("BirthdayFeature initialized")
    
    def cog_unload(self):
        """Cleanup when cog is unloaded."""
        self.birthday_check.cancel()
    
    # ===========================
    # Data Management Methods
    # ===========================

    def _get_storage(self):
        return self.config.get_storage()
    
    def load_birthdays(self, guild_id: int):
        """Load birthdays from storage for specific guild."""
        storage = self._get_storage()
        return storage.load_birthdays(guild_id)
    
    def save_birthdays(self, guild_id: int, data):
        """Save birthdays to storage for specific guild."""
        storage = self._get_storage()
        storage.save_birthdays(guild_id, data)
    
    # ===========================
    # Background Tasks
    # ===========================
    
    @tasks.loop(hours=1)
    async def birthday_check(self):
        """Check birthdays at midnight (00:00) Hanoi time and send wishes."""
        await self.bot.wait_until_ready()
        now = datetime.now(self.config.VIETNAM_TZ)
        today_key = now.strftime("%Y-%m-%d")
        # 29/02 matches only on a real 29/02 (leap years): no wish in non-leap years (owner decision)
        today_str = now.strftime("%d/%m")

        # Runs hourly and on startup; the per-guild marker (persisted) makes it once per VN day
        # and lets a bot that was down at 00:00 catch up.
        for guild in self.bot.guilds:
            try:
                storage = self._get_storage()
                if storage.load_state(guild.id).get("last_birthday_post_date") == today_key:
                    continue

                guild_config = self.config.get_guild_config(guild.id)
                birthday_channel_ids = guild_config.get_birthday_channel_ids()
                if not birthday_channel_ids:
                    continue  # Skip if no birthday channel configured

                all_ok = True
                celebrants = []  # (user_id, display name, avatar url)
                for user_id, date_str in self.load_birthdays(guild.id).items():
                    if date_str != today_str:
                        continue
                    try:
                        member = await self.bot.fetch_user(int(user_id))
                        name = member.display_name if member else f"User {user_id}"
                        avatar = getattr(getattr(member, "display_avatar", None), "url", None)
                        celebrants.append((int(user_id), name, avatar if isinstance(avatar, str) else None))
                    except Exception:
                        logging.exception(f"Failed to build birthday wish in guild {guild.id}")
                        all_ok = False

                if celebrants:
                    names = [c[1] for c in celebrants]
                    wish = random.choice(self.config.BIRTHDAY_WISHES).format(name=join_names(names))
                    embed = build_birthday_embed(
                        names, wish=wish, avatar_url=celebrants[0][2], date_label=now.strftime("%d/%m/%Y")
                    )
                    mentions = " ".join(f"<@{c[0]}>" for c in celebrants)
                    allowed = discord.AllowedMentions(
                        users=[discord.Object(id=c[0]) for c in celebrants], roles=False, everyone=False
                    )
                    # One message per day-group to every configured birthday channel.
                    for channel_id in birthday_channel_ids:
                        channel = self.bot.get_channel(channel_id)
                        if not channel:
                            continue
                        try:
                            await channel.send(content=mentions, embed=embed, allowed_mentions=allowed)
                        except Exception:
                            logging.exception(
                                f"Failed to send birthday wish in guild {guild.id}, channel {channel_id}"
                            )
                            all_ok = False

                # Marker only after the post succeeded; a failure retries next hour
                if all_ok:
                    state = storage.load_state(guild.id)  # sync read-modify-write: no await in between
                    state["last_birthday_post_date"] = today_key
                    storage.save_state(guild.id, state)
            except Exception:
                logging.exception(f"Birthday check failed for guild {guild.id}")

        gc.collect()
    
    # ===========================
    # Commands
    # ===========================
    
    @app_commands.command(name="birthday", description="Manage birthdays")
    @app_commands.describe(
        action="Action: add or list",
        user="User to add birthday for (required for 'add')",
        date="Birthday date in dd/mm format (required for 'add')"
    )
    async def birthday_cmd(self, interaction: discord.Interaction, action: str, user: discord.Member = None, date: str = None):
        """Birthday management (admin only)."""
        # Permission check
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Admin only command.", ephemeral=True)
            return
        
        guild_id = interaction.guild.id
        
        # Validate action
        valid_actions = ["add", "list"]
        is_valid, normalized_action = Validator.validate_action(action, valid_actions)
        if not is_valid:
            await interaction.response.send_message(f"❌ Invalid action. Use: {', '.join(valid_actions)}", ephemeral=True)
            return
        
        if normalized_action == "add":
            # Validate required parameters for 'add'
            if not user or not date:
                await interaction.response.send_message("❌ Usage: /birthday add [user] [dd/mm]", ephemeral=True)
                return
            
            # Validate date format
            is_valid, normalized_date = Validator.validate_date_ddmm(date)
            if not is_valid:
                await interaction.response.send_message("❌ Invalid date! Use dd/mm format (e.g., 25/12)", ephemeral=True)
                return
            
            # Validate user ID
            is_valid, user_id = Validator.validate_user_id(user.id)
            if not is_valid:
                await interaction.response.send_message("❌ Invalid user.", ephemeral=True)
                return
            
            await interaction.response.defer(ephemeral=True)  # ack first: storage I/O follows
            birthdays = self.load_birthdays(guild_id)
            birthdays[str(user_id)] = normalized_date
            self.save_birthdays(guild_id, birthdays)

            await interaction.followup.send(f"✅ Birthday for {user.display_name} set to {normalized_date}!", ephemeral=True)
            gc.collect()

        elif normalized_action == "list":
            await interaction.response.defer(ephemeral=True)  # ack first: storage + user lookups follow
            birthdays = self.load_birthdays(guild_id)
            if not birthdays:
                await interaction.followup.send("📅 No birthdays registered yet.", ephemeral=True)
                return

            names = await self._resolve_names(interaction, list(birthdays))
            msg = "📅 **Registered Birthdays:**\n"
            for user_id, date_str in birthdays.items():
                msg += f"• {names[user_id]}: {date_str}\n"

            await interaction.followup.send(msg, ephemeral=True)
            gc.collect()

    async def _resolve_names(self, interaction, user_ids):
        """Cached members first, the rest fetched concurrently (bounded) under one total timeout."""
        names = {}
        guild = interaction.guild
        sem = asyncio.Semaphore(5)

        async def fetch(user_id):
            try:
                async with sem:
                    user = await interaction.client.fetch_user(int(user_id))
                if user:
                    names[user_id] = user.display_name
            except (discord.NotFound, discord.HTTPException):
                logging.debug(f"User {user_id} not found when listing birthdays")
            except Exception as e:
                logging.error(f"Error fetching user {user_id}: {e}")

        missing = []
        for user_id in user_ids:
            member = guild.get_member(int(user_id)) if guild is not None else None
            name = getattr(member, "display_name", None)
            if isinstance(name, str):
                names[user_id] = name
            else:
                missing.append(user_id)
        if missing:
            try:
                await asyncio.wait_for(asyncio.gather(*(fetch(u) for u in missing)), timeout=8)
            except asyncio.TimeoutError:
                logging.warning("birthday list: user lookups timed out, using mentions")
        return {u: names.get(u, f"<@{u}>") for u in user_ids}

    @app_commands.command(name="birthday_channel", description="Manage birthday announcement channels")
    @app_commands.describe(
        action="Action: set, add, remove, or list",
        channel="Text channel to use for birthday announcements"
    )
    @admin_only()
    async def birthday_channel_cmd(
        self,
        interaction: discord.Interaction,
        action: str,
        channel: discord.TextChannel = None,
    ):
        """Manage birthday announcement channels (admin only)."""
        # Explicit permission check (also applies when called via callback in tests)
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "❌ This command requires Administrator permission.",
                ephemeral=True
            )
            return
        
        guild_id = interaction.guild.id

        # Validate action
        valid_actions = ["set", "add", "remove", "list"]
        is_valid, normalized_action = Validator.validate_action(action, valid_actions)
        if not is_valid:
            await interaction.response.send_message(
                f"❌ Invalid action. Use: {', '.join(valid_actions)}",
                ephemeral=True,
            )
            return

        if normalized_action != "list" and channel is None:
            await interaction.response.send_message(
                "❌ You must provide a text channel for this action.",
                ephemeral=True,
            )
            return

        # Validate channel format
        if normalized_action != "list":
            is_valid, channel_id = Validator.validate_channel_id(channel.id)
            if not is_valid:
                await interaction.response.send_message(
                    "❌ Invalid channel.",
                    ephemeral=True,
                )
                return

        await interaction.response.defer(ephemeral=True)  # ack first: guild config I/O follows
        guild_config = self.config.get_guild_config(guild_id)

        if normalized_action == "list":
            channel_ids = guild_config.get_birthday_channel_ids()
            if not channel_ids:
                await interaction.followup.send(
                    "📭 No birthday announcement channels configured yet.",
                    ephemeral=True,
                )
                return

            mentions = [f"<#{channel_id}>" for channel_id in channel_ids]
            await interaction.followup.send(
                "🎂 Birthday announcement channels:\n" + "\n".join(f"• {m}" for m in mentions),
                ephemeral=True,
            )
            return

        if normalized_action == "set":
            guild_config.set_birthday_channel_ids([channel_id])
            await interaction.followup.send(
                f"✅ Birthday channel set to {channel.mention}.",
                ephemeral=True,
            )
            return

        if normalized_action == "add":
            added = guild_config.add_birthday_channel_id(channel_id)
            if not added:
                await interaction.followup.send(
                    f"⚠️ {channel.mention} is already in the birthday channel list.",
                    ephemeral=True,
                )
                return

            await interaction.followup.send(
                f"✅ Added {channel.mention} to birthday announcement channels.",
                ephemeral=True,
            )
            return

        if normalized_action == "remove":
            removed = guild_config.remove_birthday_channel_id(channel_id)
            if not removed:
                await interaction.followup.send(
                    f"⚠️ {channel.mention} is not currently configured.",
                    ephemeral=True,
                )
                return

            await interaction.followup.send(
                f"✅ Removed {channel.mention} from birthday announcement channels.",
                ephemeral=True,
            )
            return


async def setup(bot):
    """Entry point for loading this cog."""
    from core.config import BotConfig
    await bot.add_cog(BirthdayFeature(bot, BotConfig))
