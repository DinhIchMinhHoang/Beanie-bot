"""
Channel Voice Tracking Feature
Tracks total monthly voice time per tracked channel
"""

import asyncio
import logging
import math
import re
import time
from datetime import datetime
from discord.ext import commands, tasks
from discord import app_commands
import discord
from core.storage import marker_period


class ChannelTrackingFeature(commands.Cog):
    def __init__(self, bot, config):
        self.bot = bot
        self.tree = bot.tree
        self.config = config
        
        # In-memory tracking: {channel_id: {"is_occupied": bool, "occupy_start_time": timestamp}}
        self.channel_occupancy = {}
        
        # Background tasks
        self.update_channel_names.start()
        self.monthly_reset_check.start()
        self.checkpoint_channel_stats.start()
    
    # --- Storage Helper ---
    
    def _get_storage(self):
        storage_getter = getattr(self.config, "get_storage", None)
        if not callable(storage_getter):
            return None
        storage = storage_getter()
        return storage if hasattr(storage, "load_tracked_channels") else None
    
    def _get_period_key(self):
        """Get current period key (YYYY-MM format)."""
        now = datetime.now(self.config.VIETNAM_TZ)
        return f"{now.year}-{str(now.month).zfill(2)}"
    
    def _get_channel_occupancy(self, channel_id):
        """Get current number of non-bot users in channel."""
        channel = self.bot.get_channel(channel_id)
        if not channel or not isinstance(channel, discord.VoiceChannel):
            return 0
        # Count non-bot members
        return sum(1 for m in channel.members if not m.bot)
    
    # --- Event Listeners ---
    
    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        """Track channel-level voice uptime (0→1 and 1→0 transitions)."""
        guild_id = member.guild.id
        
        # Get storage
        storage = self._get_storage()
        if storage is None:
            return
        
        tracked = storage.load_tracked_channels(guild_id)
        tracked_set = set(tracked)
        
        channel_id_before = before.channel.id if before.channel else None
        channel_id_after = after.channel.id if after.channel else None
        
        # User left a tracked channel
        if channel_id_before and channel_id_before in tracked_set:
            occupancy = self._get_channel_occupancy(channel_id_before)
            # Channel just became empty (1→0)
            if occupancy == 0:
                duration = self._record_occupancy(storage, guild_id, channel_id_before, self._get_period_key())
                if duration is not None:
                    logging.info(f"Channel {channel_id_before} became empty. Recorded {duration:.0f}s uptime")

        # User joined a tracked channel
        if channel_id_after and channel_id_after in tracked_set:
            # Occupied but no timer (e.g. bot restarted while people were inside): start one now
            self._start_timer_if_occupied(channel_id_after)

    def _start_timer_if_occupied(self, channel_id):
        if self._get_channel_occupancy(channel_id) < 1:
            return
        state = self.channel_occupancy.setdefault(channel_id, {})
        if not state.get("is_occupied"):
            state["is_occupied"] = True
            state["occupy_start_time"] = time.time()
            logging.info(f"Channel {channel_id} became occupied at {state['occupy_start_time']}")

    def _record_occupancy(self, storage, guild_id, channel_id, period, restart=False):
        """Book in-progress occupancy to `period`. Returns seconds booked, or None if not occupied."""
        state = self.channel_occupancy.get(channel_id)
        if not state or not state.get("is_occupied"):
            return None
        now = time.time()
        start_time = state.get("occupy_start_time")
        duration = now - start_time if start_time else 0.0
        if duration > 0:
            storage.add_to_channel_stats(guild_id, channel_id, period, duration)
        if restart:
            state["occupy_start_time"] = now
        else:
            state["is_occupied"] = False
        return duration

    @commands.Cog.listener()
    async def on_ready(self):
        """Resync occupancy for members already inside tracked channels (RAM is lost on restart)."""
        storage = self._get_storage()
        if storage is None:
            return
        for guild in self.bot.guilds:
            try:
                for channel_id in storage.load_tracked_channels(guild.id):
                    self._start_timer_if_occupied(channel_id)
            except Exception:
                logging.exception(f"Occupancy resync failed for guild {guild.id}")
    
    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        """Clean up tracking for deleted channels."""
        if not isinstance(channel, discord.VoiceChannel):
            return
        
        guild_id = channel.guild.id
        channel_id = channel.id
        
        storage = self._get_storage()
        if storage is None:
            return
        
        # Record in-progress time first, then remove from tracking
        self._record_occupancy(storage, guild_id, channel_id, self._get_period_key())
        storage.remove_tracked_channel(guild_id, channel_id)

        # Clean up RAM
        if channel_id in self.channel_occupancy:
            del self.channel_occupancy[channel_id]

        logging.info(f"Cleaned up tracking for deleted channel {channel_id} in guild {guild_id}")
    
    # --- Background Tasks ---
    
    @tasks.loop(minutes=5)
    async def update_channel_names(self):
        """Update tracked channel names with current stats."""
        await self.bot.wait_until_ready()
        
        for guild in self.bot.guilds:
            try:
                guild_id = guild.id
                storage = self._get_storage()
                if storage is None:
                    continue
                
                tracked = storage.load_tracked_channels(guild_id)
                period = self._get_period_key()
                
                for channel_id in tracked:
                    try:
                        channel = self.bot.get_channel(channel_id)
                        if not channel or not isinstance(channel, discord.VoiceChannel):
                            continue
                        
                        # Get stats
                        total_seconds = storage.load_channel_voice_stats(guild_id, channel_id, period)
                        total_hours = int(total_seconds / 3600)
                        
                        # Get current name and strip old suffix
                        current_name = channel.name
                        clean_name = re.sub(r'・\d+h$', '', current_name).strip()
                        
                        # Build new name
                        new_name = f"{clean_name}・{total_hours}h"
                        
                        # Update if changed
                        if new_name != current_name:
                            await channel.edit(name=new_name)
                            logging.info(f"Updated channel {channel_id} name to: {new_name}")
                        
                        # Rate limit: 1 edit per 5.5 seconds
                        await asyncio.sleep(5.5)
                    
                    except Exception as e:
                        logging.error(f"Failed to update channel {channel_id}: {e}")
            
            except Exception as e:
                logging.exception(f"Channel name update error for guild {guild.id}")
    
    @tasks.loop(hours=1)
    async def checkpoint_channel_stats(self):
        """Checkpoint in-progress occupancy to DB (for period boundaries)."""
        await self.bot.wait_until_ready()
        try:
            storage = self._get_storage()
            if storage is None:
                return
            period = self._get_period_key()
            for guild in self.bot.guilds:
                try:
                    self._checkpoint_guild(storage, guild.id, period)
                except Exception:
                    logging.exception(f"Checkpoint error for guild {guild.id}")
        except Exception:
            logging.exception("Channel checkpoint loop iteration failed")

    def _checkpoint_guild(self, storage, guild_id, period):
        """Save in-progress occupancy of a guild's tracked channels under `period`, restart timers."""
        for channel_id in storage.load_tracked_channels(guild_id):
            duration = self._record_occupancy(storage, guild_id, channel_id, period, restart=True)
            if duration is not None:
                logging.info(f"Checkpointed in-progress occupancy for channel {channel_id}: {duration:.0f}s")
    
    @tasks.loop(minutes=5)
    async def monthly_reset_check(self):
        """Check if monthly reset is needed and archive/reset stats."""
        await self.bot.wait_until_ready()
        
        now = datetime.now(self.config.VIETNAM_TZ)
        current_month = now.month
        
        for guild in self.bot.guilds:
            try:
                guild_id = guild.id
                
                storage = self._get_storage()
                if storage is None:
                    continue
                
                # Check if reset needed
                state = storage.load_state(guild_id)
                last_reset_month = state.get("last_channel_reset_month")
                
                if last_reset_month is None:
                    storage.set_guild_state(guild_id, "last_channel_reset_year", now.year)
                    storage.set_guild_state(guild_id, "last_channel_reset_month", current_month)
                    continue

                # Compare (year, month): a month-only marker skips the reset after exactly 12 months down
                marker_year, marker_month = marker_period(
                    last_reset_month, state.get("last_channel_reset_year"), now.year, current_month)
                if (marker_year, marker_month) >= (now.year, current_month):
                    continue
                
                # Monthly reset triggered
                logging.info(f"Channel monthly reset for guild {guild_id}, month {current_month}")
                
                # Archive the marker's month (where the data really is), also when months were missed
                prev_period = f"{marker_year}-{marker_month:02d}"

                # 1. Checkpoint in-progress occupancy under the OLD period, before it is archived
                self._checkpoint_guild(storage, guild_id, prev_period)

                # 2. Get tracked channels and archive their stats
                tracked = storage.load_tracked_channels(guild_id)

                for channel_id in tracked:
                    total_seconds = storage.load_channel_voice_stats(guild_id, channel_id, prev_period)
                    if total_seconds > 0:
                        storage.archive_channel_stats(guild_id, marker_year, marker_month, channel_id, total_seconds)

                # 3. Reset current stats
                storage.reset_channel_stats_for_period(guild_id, prev_period)

                # 4. Update state (re-running after a crash here is harmless: the period is already empty)
                storage.set_guild_state(guild_id, "last_channel_reset_year", now.year)
                storage.set_guild_state(guild_id, "last_channel_reset_month", current_month)
                
                logging.info(f"Channel stats reset for guild {guild_id}")
            
            except Exception as e:
                logging.exception(f"Monthly reset error for guild {guild.id}")
    
    # --- Commands ---
    
    channel = app_commands.Group(name="channel", description="Manage tracked voice channels")
    
    @channel.command(name="add", description="Start tracking a voice channel")
    @app_commands.describe(channel_id="Discord voice channel ID")
    async def channel_add(self, interaction: discord.Interaction, channel_id: str):
        """Add a voice channel to tracking."""
        await interaction.response.defer(ephemeral=True)  # ack first: storage I/O follows
        try:
            ch_id = int(channel_id)
        except ValueError:
            await interaction.followup.send("❌ Invalid channel ID", ephemeral=True)
            return

        guild_id = interaction.guild_id
        storage = self._get_storage()
        if storage is None:
            await interaction.followup.send("❌ Storage unavailable", ephemeral=True)
            return

        # Verify channel exists and is voice
        channel = self.bot.get_channel(ch_id)
        if (not channel or not isinstance(channel, discord.VoiceChannel)
                or channel.guild.id != guild_id):
            await interaction.followup.send("❌ Channel not found or not a voice channel", ephemeral=True)
            return

        # Check if already tracked
        tracked = storage.load_tracked_channels(guild_id)
        if ch_id in tracked:
            await interaction.followup.send(f"⚠️ Channel {channel.name} is already tracked", ephemeral=True)
            return

        # Add to tracking
        storage.add_tracked_channel(guild_id, ch_id)

        await interaction.followup.send(
            f"✅ Started tracking **{channel.name}**\n`{ch_id}`",
            ephemeral=True
        )
    
    @channel.command(name="remove", description="Stop tracking a voice channel")
    @app_commands.describe(channel_id="Discord voice channel ID")
    async def channel_remove(self, interaction: discord.Interaction, channel_id: str):
        """Remove a voice channel from tracking."""
        await interaction.response.defer(ephemeral=True)  # ack first: storage I/O follows
        try:
            ch_id = int(channel_id)
        except ValueError:
            await interaction.followup.send("❌ Invalid channel ID", ephemeral=True)
            return

        guild_id = interaction.guild_id
        storage = self._get_storage()
        if storage is None:
            await interaction.followup.send("❌ Storage unavailable", ephemeral=True)
            return

        # Check if tracked
        tracked = storage.load_tracked_channels(guild_id)
        if ch_id not in tracked:
            await interaction.followup.send("❌ Channel not in tracking", ephemeral=True)
            return
        
        # Get channel name
        channel = self.bot.get_channel(ch_id)
        ch_name = channel.name if channel else f"Channel {ch_id}"
        
        # Record in-progress time first, then remove from tracking
        self._record_occupancy(storage, guild_id, ch_id, self._get_period_key())
        storage.remove_tracked_channel(guild_id, ch_id)

        # Clean up RAM
        if ch_id in self.channel_occupancy:
            del self.channel_occupancy[ch_id]
        
        await interaction.followup.send(
            f"✅ Stopped tracking **{ch_name}**",
            ephemeral=True
        )
    
    @channel.command(name="list", description="View all tracked voice channels with all-time totals")
    async def channel_list(self, interaction: discord.Interaction):
        """List all tracked channels with their all-time stats."""
        await interaction.response.defer(ephemeral=True)  # ack first: storage I/O follows
        guild_id = interaction.guild_id
        storage = self._get_storage()
        if storage is None:
            await interaction.followup.send("❌ Storage unavailable", ephemeral=True)
            return

        tracked = storage.load_tracked_channels(guild_id)

        if not tracked:
            await interaction.followup.send("📭 No channels are being tracked yet", ephemeral=True)
            return
        
        embed = discord.Embed(
            title="📊 Tracked Voice Channels (All-Time)",
            color=discord.Color.blue()
        )
        
        # Discord embeds allow at most 25 fields
        shown = tracked[:25]
        for ch_id in shown:
            channel = self.bot.get_channel(ch_id)
            ch_name = channel.name if channel else f"Channel {ch_id}"

            total_seconds = storage.load_all_time_channel_stats(guild_id, ch_id)
            hours = int(total_seconds / 3600)
            minutes = int((total_seconds % 3600) / 60)
            
            embed.add_field(
                name=f"🎤 {ch_name}",
                value=f"{hours}h {minutes}m",
                inline=False
            )
        
        now = datetime.now(self.config.VIETNAM_TZ)
        note = f" | showing 25 of {len(tracked)}" if len(tracked) > 25 else ""
        embed.set_footer(text=f"Updated at {now.strftime('%d/%m/%Y %H:%M')} (Vietnam Time){note}")
        
        await interaction.followup.send(embed=embed, ephemeral=True)
    
    @channel.command(name="edit", description="(Admin) Manually edit channel stats")
    @app_commands.describe(
        channel_id="Discord voice channel ID",
        hours="Total hours to set for this month"
    )
    async def channel_edit(self, interaction: discord.Interaction, channel_id: str, hours: float):
        """Manually edit channel stats (admin only)."""
        await interaction.response.defer(ephemeral=True)  # ack first: storage I/O follows
        # Admin check
        if not interaction.user.guild_permissions.administrator:
            await interaction.followup.send("❌ Administrator permission required", ephemeral=True)
            return

        try:
            ch_id = int(channel_id)
        except ValueError:
            await interaction.followup.send("❌ Invalid channel ID", ephemeral=True)
            return

        if not math.isfinite(hours) or hours < 0:
            await interaction.followup.send("❌ Hours must be a non-negative finite number", ephemeral=True)
            return

        guild_id = interaction.guild_id
        storage = self._get_storage()
        if storage is None:
            await interaction.followup.send("❌ Storage unavailable", ephemeral=True)
            return

        # Check if tracked
        tracked = storage.load_tracked_channels(guild_id)
        if ch_id not in tracked:
            await interaction.followup.send("❌ Channel not in tracking", ephemeral=True)
            return
        
        # Convert hours to seconds
        total_seconds = hours * 3600
        period = self._get_period_key()
        
        # Update stats
        storage.save_channel_voice_stats(guild_id, ch_id, period, total_seconds)
        
        # Get channel name
        channel = self.bot.get_channel(ch_id)
        ch_name = channel.name if channel else f"Channel {ch_id}"
        
        await interaction.followup.send(
            f"✅ Updated **{ch_name}** to **{hours}h** for {period}",
            ephemeral=True
        )
    
    # --- Cog Lifecycle ---
    
    def cog_unload(self):
        """Clean up on unload."""
        self.update_channel_names.cancel()
        self.monthly_reset_check.cancel()
        self.checkpoint_channel_stats.cancel()


async def setup(bot):
    """Setup function for the Channel Tracking feature."""
    pass
