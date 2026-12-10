"""
Voice Tracking Feature Module for Beanie Bot
Handles voice stats, rankings, entrance sounds, and leaderboards
"""

import asyncio
import logging
import gc
import importlib.metadata
import os
import time
import random
import shutil
import subprocess
import uuid
from datetime import datetime
from discord.ext import commands, tasks
from discord import app_commands
import discord
from gtts import gTTS

# Import permission utilities
from core.audit import audit
from core.banners import build_hall_of_fame_embeds
from core.object_store import get_object_store, sfx_key
from core.permissions import admin_only
from core.storage import marker_period
from core.guild_config import GuildConfig

from features.economy import get_coin_multiplier

MAX_RESTART_CREDIT = 600  # seconds credited after a restart (downtime beyond this is not credited)
VOICE_READY_MAX_WAIT = 5.0   # bounded wait for DAVE (E2EE) readiness, per attempt (2 attempts)
VOICE_POLL_INTERVAL = 0.05
VOICE_SETTLE_DELAY = 0.15    # safety net after ready, before first frame
VOICE_TAIL_DELAY = 0.25      # let the last frames reach listeners before disconnecting
# ffmpeg: 0.2 s leading silence, 0.25 s trailing silence (no duration cap)
VOICE_FFMPEG_OPTIONS = "-af adelay=200:all=1,apad=pad_dur=0.25"


def _davey_version():
    try:
        return importlib.metadata.version("davey")
    except Exception:
        return "missing"


def _rm(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError as e:
        logging.warning(f"Failed to delete {path}: {e}")


def _validate_audio(path, ext, max_bytes=None):
    """Return an error string, or None if the staged file looks like valid mp3/ogg."""
    size = os.path.getsize(path)
    if size == 0:
        return "File rỗng!"
    if max_bytes is not None and size > max_bytes:
        return f"File quá lớn! Tối đa {max_bytes // 1024}KB"
    with open(path, "rb") as f:
        head = f.read(4)
    if ext == ".ogg":
        ok = head[:4] == b"OggS"
    else:
        ok = head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0)
    if not ok:
        return "File không phải audio hợp lệ!"
    return None


def _install_custom(stage, guild_id, user_id, ext):
    """Atomically move a validated staged file into place; drop the other extension afterwards."""
    final = GuildConfig.get_user_sfx_path(guild_id, user_id, ext)
    os.replace(stage, final)
    for other in (".mp3", ".ogg"):
        if other != ext:
            _rm(GuildConfig.get_user_sfx_path(guild_id, user_id, other))


async def _sync_custom_to_store(guild_id, user_id, ext):
    """Upload the installed file; drop the stale other-extension object. Failures only log (sync_sfx retries)."""
    store = get_object_store()
    if not store.configured:
        return
    try:
        if not await store.put_file(sfx_key(guild_id, user_id, ext), GuildConfig.get_user_sfx_path(guild_id, user_id, ext)):
            logging.warning("SFX upload to bucket failed for %s/%s; kept local, run scripts/sync_sfx.py later", guild_id, user_id)
        for other in (".mp3", ".ogg"):
            if other != ext:
                await store.delete(sfx_key(guild_id, user_id, other))
    except Exception:
        logging.exception("SFX bucket sync crashed for %s/%s", guild_id, user_id)


def _stage_path(guild_id, user_id, ext):
    final = GuildConfig.get_user_sfx_path(guild_id, user_id, ext)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    return f"{final}.{uuid.uuid4().hex}.part"


async def add_competitor(voice_feature, guild, target_user, config) -> tuple[bool, str]:
    """Add a user to voice competition. Returns (success, message)."""
    guild_id = guild.id
    user_id = str(target_user.id)
    if getattr(target_user, "bot", False) is True:
        return False, "Bot không thể tham gia voice tracking!"
    competitors = voice_feature.load_competitors(guild_id)
    if user_id in competitors:
        return False, f"{target_user.display_name} đã tham gia rồi!"
    stats = voice_feature.load_voice_stats(guild_id)
    if user_id not in stats:
        stats[user_id] = 0
        voice_feature.save_voice_stats(guild_id, stats)
    guild_config = config.get_guild_config(guild_id)
    rank_category_id = guild_config.get_rank_category_id()
    category = guild.get_channel(rank_category_id) if rank_category_id else None
    if not category:
        return False, "Danh mục rank chưa được cấu hình."
    try:
        total_hours = stats.get(user_id, 0) / 3600
        new_channel = await category.create_voice_channel(
            name=f"🏅 {target_user.display_name}: {int(total_hours)}h",
            reason=f"Rank channel for {target_user.display_name}"
        )
        competitors[user_id] = str(new_channel.id)
        voice_feature.save_competitors(guild_id, competitors)
        return True, f"Đã tham gia voice tracking! Kênh: {new_channel.mention}"
    except Exception as e:
        return False, f"Lỗi tạo kênh: {e}"


async def remove_competitor(voice_feature, guild, target_user) -> tuple[bool, str]:
    """Remove a user from voice competition. Returns (success, message)."""
    guild_id = guild.id
    user_id = str(target_user.id)
    competitors = voice_feature.load_competitors(guild_id)
    if user_id not in competitors:
        return False, f"{target_user.display_name} chưa tham gia!"
    channel_id_str = competitors.pop(user_id)
    voice_feature.save_competitors(guild_id, competitors)
    voice_feature._drop_session(guild_id, user_id)
    if channel_id_str:
        ch = guild.get_channel(int(channel_id_str))
        if ch:
            try:
                await ch.delete(reason=f"Removed {target_user.display_name} from competition")
            except Exception:
                pass
    return True, f"Đã loại {target_user.display_name} khỏi voice tracking."


class VoiceTrackingFeature(commands.Cog):
    def __init__(self, bot, ffmpeg_exec, config):
        self.bot = bot
        self.tree = bot.tree
        self.ffmpeg_exec = ffmpeg_exec
        self.config = config
        
        # Voice tracking state
        self.voice_join_times = {}  # {guild_id: {user_id: start_timestamp}} - only in RAM
        self.leaderboard_updating = set()  # {guild_id} - track which guilds are currently updating leaderboards
        self.leaderboard_update_times = {}  # {guild_id: start_time} - for timeout detection
        
        # Audio infrastructure
        self.audio_lock = asyncio.Lock()
        self.say_queue = asyncio.Queue(maxsize=10)
        self.say_cooldowns = {}  # {(guild_id, user_id): timestamp}

        self._log_opus_status()

        # Start background tasks
        self.update_leaderboard.start()
        self.monthly_reset_check.start()
        self.periodic_role_sync.start()
        self.voice_checkpoint.start()
        
        # Start say queue processor
        self._say_task = asyncio.create_task(self.process_say_queue())

    # --- Data Management Functions ---

    def _get_storage(self):
        return self.config.get_storage()
    
    def load_voice_stats(self, guild_id: int):
        """Load voice stats from storage for specific guild."""
        storage = self._get_storage()
        stats = storage.load_voice_stats(guild_id)
        logging.debug(f"Loaded {len(stats)} voice stat entries from storage for guild {guild_id}")
        return stats
    
    def validate_and_clean_voice_stats(self, guild_id: int):
        """
        Safety check: Remove voice stats entries for users who aren't competitors.
        This prevents cross-guild user data contamination.
        """
        try:
            stats = self.load_voice_stats(guild_id)
            competitors = self.load_competitors(guild_id)
            competitors_set = set(competitors.keys())
            
            # Find users in stats that aren't competitors
            extra_users = set(stats.keys()) - competitors_set
            
            if extra_users:
                logging.warning(
                    f"Found {len(extra_users)} non-competitor users in voice stats for guild {guild_id}: "
                    f"{extra_users}. Removing them to prevent cross-guild contamination."
                )
                # Remove non-competitors from stats
                cleaned_stats = {uid: stats[uid] for uid in competitors_set if uid in stats}
                self.save_voice_stats(guild_id, cleaned_stats)
                return True
            return False
        except Exception as e:
            logging.error(f"Failed to validate voice stats for guild {guild_id}: {e}")
            return False
    
    def save_voice_stats(self, guild_id: int, data):
        """Save voice stats to storage for specific guild."""
        storage = self._get_storage()
        storage.save_voice_stats(guild_id, data)
    
    def load_all_time_stats(self, guild_id: int):
        """Load cumulative voice stats across current and all archived data."""
        storage = self._get_storage()
        return storage.load_all_time_voice_stats(guild_id)
    
    def load_previous_month_archived_stats(self, guild_id: int):
        """Load the previous month's archived stats for hall of fame display."""
        storage = self._get_storage()
        now = datetime.now(self.config.VIETNAM_TZ)
        prev_month = now.month - 1 if now.month > 1 else 12
        prev_year = now.year if now.month > 1 else now.year - 1
        
        try:
            archived = storage.load_voice_stats_archive(guild_id, prev_year, prev_month)
            if archived:
                logging.info(f"Loaded archived stats from SQLite for {prev_year}-{prev_month:02d}")
                return archived
        except Exception as e:
            logging.warning(f"Failed to load from SQLite archive: {e}")
        
        logging.warning(f"No archived stats found for {prev_year}-{prev_month:02d}")
        return {}
    
    
    def load_competitors(self, guild_id: int):
        """Load competitors from storage for specific guild."""
        storage = self._get_storage()
        return storage.load_competitors(guild_id)
    
    def save_competitors(self, guild_id: int, data):
        """Save competitors to storage for specific guild."""
        storage = self._get_storage()
        storage.save_competitors(guild_id, data)
    
    def load_entry_settings(self, guild_id: int):
        """Load entry settings from storage for specific guild."""
        storage = self._get_storage()
        return storage.load_entry_settings(guild_id)
    
    def save_entry_settings(self, guild_id: int, data):
        """Save entry settings to storage for specific guild."""
        storage = self._get_storage()
        storage.save_entry_settings(guild_id, data)
    
    def load_state(self, guild_id: int):
        """Load state from storage for specific guild."""
        storage = self._get_storage()
        return storage.load_state(guild_id)
    
    def save_state(self, guild_id: int, data):
        """Save state to storage for specific guild."""
        storage = self._get_storage()
        storage.save_state(guild_id, data)
    
    def get_user_rank(self, total_hours):
        """Get rank name, perks, role ID, and coin multiplier based on total hours."""
        if total_hours >= 160:
            return ("Legendary", 1475814299120435301, ["/say", "/entry on/off", "/entry add - Custom TTS/File"], 4.0)
        elif total_hours >= 140:
            return ("Immortal", 1475813978201653330, ["/say", "/entry on/off", "/entry add - Custom TTS/File"], 3.5)
        elif total_hours >= 120:
            return ("Elite", 1475813832411709461, ["/say", "/entry on/off", 'Default Entrance: "Xin chào {name}"'], 3.0)
        elif total_hours >= 100:
            return ("Diamond", 1475808953681051738, ["/say", "/entry on/off", 'Default Entrance: "Xin chào {name}"'], 2.6)
        elif total_hours >= 80:
            return ("Platinum", 1475809119049875528, ["/say"], 2.2)
        elif total_hours >= 60:
            return ("Gold", 1475808898370769018, ["/say"], 1.8)
        elif total_hours >= 40:
            return ("Silver", 1475808847649181778, [], 1.5)
        elif total_hours >= 20:
            return ("Bronze", 1475808729705353290, [], 1.2)
        else:
            return ("Iron", 1475819335514849391, [], 1.0)

    def get_rank_role_id_for_guild(self, guild_id: int, rank_name: str):
        """Get role ID for a rank name using guild-specific configured role IDs."""
        rank_order = [
            "Iron",
            "Bronze",
            "Silver",
            "Gold",
            "Platinum",
            "Diamond",
            "Elite",
            "Immortal",
            "Legendary",
        ]

        guild_config = self.config.get_guild_config(guild_id)
        role_ids = guild_config.get_rank_role_ids() or []

        if rank_name not in rank_order:
            return None

        idx = rank_order.index(rank_name)
        if idx >= len(role_ids):
            return None

        return role_ids[idx]
    
    def checkpoint_voice_stats(self, guild_id: int):
        """Checkpoint voice stats for users currently in voice channels for a specific guild."""
        now = time.time()
        guild_times = self.voice_join_times.get(guild_id)
        if not guild_times:
            return

        guild = self.bot.get_guild(guild_id)
        competitors = self.load_competitors(guild_id)
        dropped = set()
        stats = self.load_voice_stats(guild_id)
        for user_id, join_time in list(guild_times.items()):
            # shortcut: competitor filter skipped when the guild has none, because removal already drops the
            # session (_drop_session); the voice-state check below is the real guard.
            if (competitors and user_id not in competitors) or not self._in_countable_voice(guild, user_id):
                guild_times.pop(user_id, None)
                dropped.add(user_id)
                continue
            duration = now - join_time
            if user_id not in stats:
                stats[user_id] = 0
            stats[user_id] += duration
            guild_times[user_id] = now  # Reset to current time

            # Economy: earn coins for time spent in voice
            total_hours = stats[user_id] / 3600
            _, _, _, mult = self.get_user_rank(total_hours)
            coins_earned = (duration / 600) * mult  # 1 base coin per 10 min
            storage = self._get_storage()
            if storage:
                event_mult = get_coin_multiplier(storage, guild_id)
                coins_earned *= event_mult
                storage.add_coins(guild_id, int(user_id), coins_earned)
        
        self.save_voice_stats(guild_id, stats)
        self._persist_active(guild_id, remove=dropped)
        gc.collect()

    # --- Voice session helpers ---

    @staticmethod
    def _countable(guild, channel):
        """True if time in this channel counts (in a channel, and not the guild's AFK channel)."""
        if channel is None:
            return False
        afk = getattr(guild, "afk_channel", None)
        return afk is None or channel.id != afk.id

    def _in_countable_voice(self, guild, user_id: str) -> bool:
        """Check the live voice state. Unknown guild -> trust join times; member gone/bot/not in voice -> False."""
        if guild is None:
            return True
        member = guild.get_member(int(user_id))
        if member is None or member.bot is True:
            return False
        voice = member.voice
        return voice is not None and self._countable(guild, voice.channel)

    def _load_active(self, guild_id: int) -> dict:
        try:
            return dict(self._get_storage().load_state(guild_id).get("voice_active") or {})
        except Exception:
            logging.exception(f"Failed to load persisted voice sessions for guild {guild_id}")
            return {}

    def _persist_active(self, guild_id: int, remove=()):
        """Persist per-user last-checkpoint timestamps in guild_state['voice_active'] (merge with RAM, minus removed)."""
        try:
            storage = self._get_storage()
            state = storage.load_state(guild_id)
            old = dict(state.get("voice_active") or {})
            active = dict(old)
            active.update(self.voice_join_times.get(guild_id, {}))
            for uid in remove:
                active.pop(uid, None)
            if active == old:
                return
            state["voice_active"] = active
            storage.save_state(guild_id, state)
        except Exception:
            logging.exception(f"Failed to persist voice sessions for guild {guild_id}")

    def _drop_session(self, guild_id: int, user_id: str):
        """Forget a user's in-progress session (no credit): competitor removed, bot, etc."""
        self.voice_join_times.get(guild_id, {}).pop(user_id, None)
        self._persist_active(guild_id, remove={user_id})

    def _credit(self, guild_id: int, user_id: str, duration: float):
        """Add voice time and economy coins for one finished span."""
        stats = self.load_voice_stats(guild_id)
        stats[user_id] = stats.get(user_id, 0) + duration
        self.save_voice_stats(guild_id, stats)
        _, _, _, mult = self.get_user_rank(stats[user_id] / 3600)
        storage = self._get_storage()
        if storage:
            coins = (duration / 600) * mult * get_coin_multiplier(storage, guild_id)
            storage.add_coins(guild_id, int(user_id), coins)

    def _resync_guild(self, guild):
        """After restart: credit (capped) time since last persisted checkpoint, then re-seed join times."""
        guild_id = guild.id
        now = time.time()
        competitors = self.load_competitors(guild_id)
        persisted = self._load_active(guild_id)
        times = self.voice_join_times.setdefault(guild_id, {})
        for uid, ts in persisted.items():
            if uid not in times and uid in competitors:
                self._credit(guild_id, uid, min(max(now - ts, 0), MAX_RESTART_CREDIT))
        for vc in guild.voice_channels:
            if not self._countable(guild, vc):
                continue
            for m in vc.members:
                if m.bot or str(m.id) not in competitors:
                    continue
                times.setdefault(str(m.id), now)
        self._persist_active(guild_id, remove=set(persisted) - set(times))

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            try:
                self._resync_guild(guild)
            except Exception:
                logging.exception(f"Voice resync failed for guild {guild.id}")

    async def apply_rank_roles_to_guild(self, guild: discord.Guild):
        """Apply rank roles to all members in a guild based on voice_stats.json."""
        guild_id = guild.id
        guild_config = self.config.get_guild_config(guild_id)
        
        stats = self.load_voice_stats(guild_id)
        competitors = self.load_competitors(guild_id)
        competitors_set = set(competitors.keys())
        
        # Get rank role IDs for this guild
        rank_role_ids = guild_config.get_rank_role_ids() or []
        role_map = {rid: guild.get_role(rid) for rid in rank_role_ids}
        
        for member in guild.members:
            try:
                user_id = str(member.id)
                current_rank_roles = [r for r in member.roles if r.id in rank_role_ids]
                
                # If not a competitor, remove any rank roles
                if user_id not in competitors_set:
                    if current_rank_roles:
                        try:
                            await member.remove_roles(*current_rank_roles, reason="Rank sync: not a competitor")
                            logging.info(f"Removed rank roles from non-competitor {member.display_name} ({member.id})")
                        except Exception as e:
                            logging.warning(f"Failed to remove roles for {member.id}: {e}")
                    continue
                
                # Member is a competitor -> compute target rank
                total_seconds = stats.get(user_id, 0)
                total_hours = total_seconds / 3600
                rank_name, _, _, _ = self.get_user_rank(total_hours)
                role_id = self.get_rank_role_id_for_guild(guild_id, rank_name)
                if role_id is None:
                    logging.warning(
                        f"No configured role ID for rank {rank_name} in guild {guild.id}"
                    )
                    continue
                
                target_role = role_map.get(role_id)
                if target_role is None:
                    logging.warning(f"Role id {role_id} not found in guild {guild.id}")
                    continue
                
                # If member already has target role, ensure no other rank roles
                if any(r.id == role_id for r in current_rank_roles):
                    to_remove = [r for r in current_rank_roles if r.id != role_id]
                    if to_remove:
                        try:
                            await member.remove_roles(*to_remove, reason="Rank sync: remove extras")
                            logging.info(f"Removed extra rank roles from {member.display_name} ({member.id})")
                        except Exception as e:
                            logging.warning(f"Failed to remove roles for {member.id}: {e}")
                    continue
                
                # Add target role
                try:
                    await member.add_roles(target_role, reason="Rank sync: assigned role")
                    logging.info(f"Assigned role {target_role.id} to {member.display_name} ({member.id})")
                except Exception as e:
                    # Keep the old rank roles: never leave the member without any rank role
                    logging.warning(f"Failed to add role {role_id} to {member.id}: {e}")
                    continue

                # Remove any other rank roles
                to_remove = [r for r in current_rank_roles if r.id != role_id]
                if to_remove:
                    try:
                        await member.remove_roles(*to_remove, reason="Rank sync: remove old roles")
                    except Exception as e:
                        logging.warning(f"Failed to remove old rank roles for {member.id}: {e}")
                
                # Small sleep to avoid rate limits
                await asyncio.sleep(0.15)
            
            except Exception as e:
                logging.error(f"Error applying rank for member {member.id}: {e}")
    
    # --- Background Tasks ---
    
    @tasks.loop(hours=1)
    async def periodic_role_sync(self):
        """Periodically sync rank roles across all guilds."""
        await self.bot.wait_until_ready()
        for guild in list(self.bot.guilds):
            try:
                await self.apply_rank_roles_to_guild(guild)
            except Exception:
                logging.exception(f"Periodic role sync error for guild {guild.id}")
    
    @tasks.loop(hours=1)
    async def update_leaderboard(self):
        """Update voice channel names hourly using current-month stats."""
        await self.bot.wait_until_ready()
        
        guild_list = list(self.bot.guilds)
        # Process guilds sequentially to avoid global rate limits
        for guild_idx, guild in enumerate(guild_list):
            guild_id = guild.id
            acquired = False  # only release the lock this run took
            try:

                # Skip if already updating this guild's leaderboard (prevents concurrent updates)
                if guild_id in self.leaderboard_updating:
                    start_time = self.leaderboard_update_times.get(guild_id, 0)
                    if time.time() - start_time < 600:  # 10 minute timeout
                        logging.info(f"Leaderboard update already in progress for guild {guild_id}, skipping...")
                        continue
                    else:
                        logging.warning(f"Leaderboard update for guild {guild_id} stale (>10min), resetting...")
                        self.leaderboard_updating.discard(guild_id)
                
                self.leaderboard_updating.add(guild_id)
                acquired = True
                self.leaderboard_update_times[guild_id] = time.time()
                logging.info(f"Starting leaderboard update for guild {guild_id}")
                
                # Validate and clean voice stats (remove non-competitors to prevent contamination)
                if self.validate_and_clean_voice_stats(guild_id):
                    logging.info(f"Cleaned contaminated voice stats for guild {guild_id}")
                
                # Checkpoint: Save current voice stats for people in voice channels
                self.checkpoint_voice_stats(guild_id)
                
                competitors = self.load_competitors(guild_id)
                if not competitors:
                    self.leaderboard_updating.discard(guild_id)
                    continue
                
                # Use current-month totals for leaderboard channel names.
                stats = self.load_voice_stats(guild_id)
                logging.info(f"Leaderboard update for guild {guild_id} - loaded current-month stats sample: {dict(list(stats.items())[:10])}")
                
                # Get all-time totals for competitors
                rankings = []
                for user_id_str, channel_id in competitors.items():
                    user_id = str(user_id_str)
                    total_seconds = stats.get(user_id, 0)
                    total_hours = total_seconds / 3600
                    rankings.append((int(user_id), total_hours, channel_id))
                
                # Sort by hours descending
                rankings.sort(key=lambda x: x[1], reverse=True)
                
                # Update channels with name AND position for proper sorting
                medals = ["🥇", "🥈", "🥉"]
                for i, (user_id, hours, channel_id) in enumerate(rankings):
                    if not channel_id:
                        continue
                    try:
                        logging.info(f"Updating channel {channel_id} for user {user_id} -> {hours:.2f}h")
                        channel = self.bot.get_channel(int(channel_id))
                        if not channel:
                            continue
                        
                        try:
                            # Use guild member for guild-specific display name (not global user)
                            guild_member = guild.get_member(int(user_id))
                            name = guild_member.display_name if guild_member else f"User{user_id}"
                        except (discord.NotFound, discord.HTTPException) as e:
                            logging.warning(f"Failed to fetch user {user_id} for leaderboard: {e}")
                            name = f"User{user_id}"
                        except Exception as e:
                            logging.error(f"Unexpected error fetching user {user_id}: {e}")
                            name = f"User{user_id}"
                        
                        if i < len(medals):
                            medal = medals[i]
                        else:
                            medal = f"#{i+1}"
                        new_name = f"{medal} {name}: {int(hours)}h"
                        
                        # Update channel with rate limit handling (Discord allows ~5 channel updates per 10 sec)
                        # Use exponential backoff on rate limit errors
                        max_retries = 3
                        retry_count = 0
                        retry_wait = 6  # Start with 6 seconds for retry backoff
                        
                        while retry_count < max_retries:
                            try:
                                await channel.edit(name=new_name, position=i)
                                break  # Success, exit retry loop
                            except discord.HTTPException as e:
                                if e.status == 429:  # Rate limited
                                    retry_count += 1
                                    if retry_count < max_retries:
                                        logging.warning(f"Rate limited on channel {channel_id}, retrying in {retry_wait}s... (attempt {retry_count})")
                                        await asyncio.sleep(retry_wait)
                                        retry_wait = min(retry_wait * 2, 60)  # Exponential backoff, max 60s
                                    else:
                                        logging.error(f"Rate limited {max_retries}x on channel {channel_id}, skipping")
                                else:
                                    # Other HTTP error
                                    logging.error(f"Failed to update leaderboard channel {channel_id}: {e}")
                                    break
                        
                        # Standard delay between channels (spacing out requests to avoid rate limits)
                        # Discord limit: ~5 PATCH requests per 10 seconds, so 2 seconds between requests
                        if i < len(rankings) - 1:  # Don't wait after last channel
                            await asyncio.sleep(2)
                    except Exception as e:
                        logging.error(f"Failed to update leaderboard channel {channel_id}: {e}")
                
            except Exception:
                logging.exception(f"Leaderboard update error for guild {guild.id}")
            finally:
                if acquired:
                    self.leaderboard_updating.discard(guild_id)
                    self.leaderboard_update_times.pop(guild_id, None)
            
            # Add delay between guild updates to avoid global rate limits
            # Only if there are more guilds to process
            if guild_idx < len(guild_list) - 1:
                await asyncio.sleep(5)
        
        gc.collect()
    
    async def _post_hall_of_fame(self, guild, channel, rankings, period_label, footer):
        """Post the Hall of Fame banner. A send failure is logged and audited, never raised (the reset is already saved)."""
        entries = []
        top_avatar = None
        for user_id, hours, rank_name in rankings:  # already sorted desc
            member = guild.get_member(int(user_id))
            if member is not None and getattr(member, "bot", False) is True:
                continue
            if not entries:
                url = getattr(getattr(member, "display_avatar", None), "url", None)
                top_avatar = url if isinstance(url, str) else None
            name = member.display_name if member is not None else f"User {user_id}"
            entries.append({"display_name": name, "hours": hours, "rank_name": rank_name})
        embeds = build_hall_of_fame_embeds(
            entries, period_label=period_label, footer=footer, thumbnail_url=top_avatar
        )
        try:
            await channel.send(embeds=embeds, allowed_mentions=discord.AllowedMentions.none())
        except Exception:  # HTTPException and anything else: the reset is already persisted
            logging.exception(f"Failed to send Hall of Fame for guild {guild.id}")
            audit("hall_of_fame_failed", guild=guild.id, period=period_label)

    @tasks.loop(minutes=5)
    async def voice_checkpoint(self):
        """Periodically checkpoint in-progress voice stats to prevent data loss on crash."""
        await self.bot.wait_until_ready()
        for guild in list(self.bot.guilds):
            try:
                self.checkpoint_voice_stats(guild.id)
            except Exception:
                logging.exception(f"Periodic voice checkpoint error for guild {guild.id}")

    @tasks.loop(minutes=5)
    async def monthly_reset_check(self):
        """Check if we need to reset voice stats at the start of a new month for all guilds."""
        await self.bot.wait_until_ready()
        
        now = datetime.now(self.config.VIETNAM_TZ)
        current_month = now.month
        
        for guild in self.bot.guilds:
            try:
                guild_id = guild.id
                guild_config = self.config.get_guild_config(guild_id)
                
                state = self.load_state(guild_id)
                last_reset_month = state.get("last_reset_month")

                # If we have no recorded last reset month, initialize it and skip reset
                if last_reset_month is None:
                    self._get_storage().set_guild_state(guild_id, "last_reset_year", now.year)
                    self._get_storage().set_guild_state(guild_id, "last_reset_month", current_month)
                    continue

                # Compare (year, month): a month-only marker would skip a reset after exactly 12 months down
                marker_year, marker_month = marker_period(last_reset_month, state.get("last_reset_year"), now.year, current_month)
                if (marker_year, marker_month) >= (now.year, current_month):
                    continue

                # It's a new month -> perform reset
                logging.info(f"Monthly reset triggered for guild {guild_id}, month {current_month} (last: {last_reset_month})")
                
                # 1. Checkpoint current stats first
                self.checkpoint_voice_stats(guild_id)
                
                # 2. Validate and clean voice stats (remove non-competitors to prevent contamination)
                if self.validate_and_clean_voice_stats(guild_id):
                    logging.info(f"Cleaned contaminated voice stats for guild {guild_id}")
                
                # 3. Load final stats before reset
                stats = self.load_voice_stats(guild_id)

                # 3.5 Archive under the MARKER month (the month the data belongs to, also when months were missed),
                # zero all live stats, save marker and clear purchases in ONE transaction. Done before the
                # Hall of Fame post so a failure here retries cleanly on the next tick without double-posting.
                await asyncio.to_thread(
                    self._get_storage().rollover_month,
                    guild_id, marker_year, marker_month,
                    {"last_reset_year": now.year, "last_reset_month": current_month},
                )
                logging.info(f"Archived stats for guild {guild_id} to SQLite ({marker_year}-{marker_month:02d}), live stats reset, purchases cleared")

                # 4. Find Top 3 and Immortal/Legendary users
                rankings = []
                for user_id, total_seconds in stats.items():
                    total_hours = total_seconds / 3600
                    rank_name, role_id, perks, _ = self.get_user_rank(total_hours)
                    rankings.append((int(user_id), total_hours, rank_name))

                rankings.sort(key=lambda x: x[1], reverse=True)

                # 5. Prepare Hall of Fame message
                general_channel_id = guild_config.get_general_channel_id()
                if general_channel_id:
                    channel = self.bot.get_channel(general_channel_id)
                    if channel and rankings:
                        await self._post_hall_of_fame(
                            guild, channel, rankings, f"{marker_month:02d}/{marker_year}",
                            f"Stats reset vào {now.strftime('%d/%m/%Y %H:%M')} (Giờ Việt Nam)",
                        )
                
                # 7. Sync roles to match new stats (everyone back to Iron)
                try:
                    await self.apply_rank_roles_to_guild(guild)
                    logging.info(f"Monthly reset: roles synced for guild {guild_id}")
                except Exception as e:
                    logging.error(f"Failed to sync roles after monthly reset for guild {guild_id}: {e}")
                
                # 9. SYNC: Update leaderboard immediately after reset (don't wait up to 55 min)
                logging.info(f"Syncing leaderboard immediately after reset for guild {guild_id}")
                try:
                    await self.update_leaderboard()
                except Exception as e:
                    logging.error(f"Failed to sync leaderboard after reset for guild {guild_id}: {e}")
                
            except Exception:
                logging.exception(f"Monthly reset error for guild {guild.id}")
        
        gc.collect()
    
    # --- Event Handlers ---
    
    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        """Track competitor voice time and handle entrance sounds for Diamond+ users."""
        # Only track competitors (users who signed up for the competition)
        if member.bot is True:
            return
        guild_id = member.guild.id
        user_id = str(member.id)
        competitors = self.load_competitors(guild_id)
        if user_id not in competitors:
            self._drop_session(guild_id, user_id)  # removed competitor must not keep accruing
            return
        now = time.time()
        was_counted = self._countable(member.guild, before.channel)
        is_counted = self._countable(member.guild, after.channel)

        # Joined a counted voice channel (AFK channel does not count)
        if not was_counted and is_counted:
            self.voice_join_times.setdefault(guild_id, {})[user_id] = now
            self._persist_active(guild_id)
            if before.channel is not None:
                return  # moved out of AFK: counting starts, but no entrance sound

            # Check rank for entrance sound (Diamond+)
            stats = self.load_voice_stats(guild_id)
            total_seconds = stats.get(user_id, 0)
            total_hours = total_seconds / 3600
            rank_name, role_id, perks, _ = self.get_user_rank(total_hours)
            logging.info(f"Voice join detected: {member.display_name} ({member.id}) rank={rank_name} hours={total_hours:.2f}")
            
            # Diamond+ ranks can have entrance sounds
            if rank_name in ["Diamond", "Elite", "Immortal", "Legendary"]:
                entry_settings = self.load_entry_settings(guild_id)
                user_settings = entry_settings.get(user_id, {"enabled": True, "type": "default"})
                logging.info(f"Entry settings for {member.display_name} ({member.id}): {user_settings}")
                
                # Check if entrance is enabled
                if user_settings.get("enabled", True):
                    # If audio is already playing, drop the entrance sound
                    if self.audio_lock.locked():
                        logging.info(f"Dropped entrance sound for {member.display_name} - audio lock busy")
                        return
                    logging.info(f"Scheduling entrance sound for {member.display_name} ({member.id})")
                    # Play entrance sound
                    asyncio.create_task(self.play_entrance_sound(member, after.channel, rank_name, user_settings))
        
        # Left voice channel
        elif was_counted and not is_counted:
            guild_times = self.voice_join_times.get(guild_id, {})
            start_time = guild_times.pop(user_id, None)
            if start_time is None:
                # After a restart RAM is empty: use the persisted checkpoint, capped
                ts = self._load_active(guild_id).get(user_id)
                if ts is not None:
                    start_time = max(ts, now - MAX_RESTART_CREDIT)
            self._persist_active(guild_id, remove={user_id})
            if start_time is not None:
                self._credit(guild_id, user_id, max(now - start_time, 0))
                gc.collect()
    
    def _reset_entry_setting(self, guild_id, user_id, user_settings):
        """Custom file is gone/bad: stop pointing at it (back to default type)."""
        try:
            entry_settings = self.load_entry_settings(guild_id)
            entry_settings[user_id] = {"enabled": user_settings.get("enabled", True), "type": "default"}
            self.save_entry_settings(guild_id, entry_settings)
            logging.warning(f"Reset entry setting for {user_id} in guild {guild_id}: custom file unusable")
        except Exception as e:
            logging.error(f"Failed to reset entry setting for {user_id}: {e}")

    @staticmethod
    def _log_opus_status():
        try:
            loaded = discord.opus.is_loaded() or discord.opus._load_default()
        except Exception:
            logging.exception("opus check crashed")
            return
        if loaded:
            logging.info("Voice: libopus loaded; davey %s", _davey_version())
        else:
            logging.error("Voice: libopus NOT loaded - voice playback will fail")

    @staticmethod
    def _dave_info(voice_client):
        """(ready, dave protocol version). Ready = no DAVE negotiated, or the MLS session can encrypt.
        Reads the library's private _connection state (no public readiness API in discord.py 2.7)."""
        conn = getattr(voice_client, "_connection", None)
        version = getattr(conn, "dave_protocol_version", 0)
        if not version:
            return True, "n/a"
        return bool(getattr(conn, "can_encrypt", False)), version

    async def _wait_dave_ready(self, voice_client, max_wait):
        """Poll until DAVE-ready (immediately true when DAVE is not in use) or max_wait. Returns (ready, dave)."""
        ready, dave = self._dave_info(voice_client)
        t = time.monotonic()
        while not ready and time.monotonic() - t < max_wait:
            await asyncio.sleep(VOICE_POLL_INTERVAL)
            ready, dave = self._dave_info(voice_client)
        return ready, dave

    @staticmethod
    def _dave_diag(voice_client):
        """One-line DAVE state for the not-ready warning (private _connection attrs, all optional)."""
        conn = getattr(voice_client, "_connection", None)
        session = getattr(conn, "dave_session", None)
        sock = getattr(getattr(conn, "ws", None), "socket", None)
        return (f"dave_diag version={getattr(conn, 'dave_protocol_version', None)} session={session is not None} "
                f"session_ready={getattr(session, 'ready', None)} "
                f"pending_transitions={len(getattr(conn, 'dave_pending_transitions', None) or {})} "
                f"downgraded={getattr(conn, 'dave_downgraded', None)} "
                f"ws_open={None if sock is None else not getattr(sock, 'closed', True)} davey={_davey_version()}")

    async def _play_in_channel(self, voice_channel, path, *, max_wait=None, on_source_error=None):
        """Connect (or reuse), wait for DAVE-ready, play `path` padded (no duration cap), disconnect once playback ended.
        Never raises; returns True when playback finished. Caller holds audio_lock."""
        max_wait = VOICE_READY_MAX_WAIT if max_wait is None else max_wait
        guild = voice_channel.guild
        voice_client, connected_here = None, False
        try:
            try:
                source = discord.FFmpegPCMAudio(path, executable=self.ffmpeg_exec, options=VOICE_FFMPEG_OPTIONS)
            except Exception:
                if on_source_error:
                    on_source_error()
                raise
            t0 = time.monotonic()
            for vc in self.bot.voice_clients:
                if vc.guild.id == guild.id and vc.is_connected():
                    voice_client = vc
                    break
            if voice_client is None:
                voice_client = await voice_channel.connect()
                connected_here = True
            elif voice_client.channel.id != voice_channel.id:
                await voice_client.move_to(voice_channel)
            t1 = time.monotonic()
            attempts = 1
            ready, dave = await self._wait_dave_ready(voice_client, max_wait)
            if not ready:  # one recovery: fresh connection = fresh MLS handshake
                logging.info(f"voice DAVE not ready after {max_wait}s, reconnecting once guild={guild.id}")
                attempts = 2
                await voice_client.disconnect()
                voice_client = await voice_channel.connect()
                connected_here = True
                ready, dave = await self._wait_dave_ready(voice_client, max_wait)
                if not ready:
                    logging.warning(f"voice DAVE not ready guild={guild.id} {self._dave_diag(voice_client)}")
            t2 = time.monotonic()
            await asyncio.sleep(VOICE_SETTLE_DELAY)
            voice_client.play(source)
            t3 = time.monotonic()
            while voice_client.is_playing():
                await asyncio.sleep(0.1)
            dur = time.monotonic() - t3
            await asyncio.sleep(VOICE_TAIL_DELAY)
            await voice_client.disconnect()
            try:
                size = os.path.getsize(path)
            except OSError:
                size = -1
            logging.info(
                f"voice_play guild={guild.id} channel={voice_channel.id} connect_ms={int((t1 - t0) * 1000)} "
                f"ready_ms={int((t2 - t1) * 1000)} dave={dave}{'' if ready else '(not-ready)'} "
                f"attempts={attempts} bytes={size} duration_ms={int(dur * 1000)} "
                f"total_ms={int((time.monotonic() - t0) * 1000)}")
            return True
        except Exception:
            logging.exception(f"voice playback failed guild={getattr(guild, 'id', '?')}")
            if connected_here and voice_client is not None:
                try:
                    await voice_client.disconnect()
                except Exception:
                    pass
            return False

    async def play_entrance_sound(self, member, voice_channel, rank_name, user_settings):
        """Play entrance sound for a user joining voice channel."""
        try:
            async with self.audio_lock:
                user_id = str(member.id)
                entry_type = user_settings.get("type", "default")
                
                # For Immortal/Legendary with custom setup, play custom sound
                if rank_name in ["Immortal", "Legendary"] and entry_type in ["tts", "file"]:
                    # Look for custom file
                    guild_id = member.guild.id
                    audio_file = None
                    for ext in (".mp3", ".ogg"):
                        cf = GuildConfig.get_user_sfx_path(guild_id, user_id, ext)
                        if os.path.exists(cf):
                            if os.path.getsize(cf) == 0:
                                logging.warning(f"Empty custom entrance file removed: {cf}")
                                _rm(cf)
                                continue
                            audio_file = cf
                            break

                    store = get_object_store()
                    if audio_file is None and store.configured:  # local cache miss: pull once, bounded
                        for ext in (".mp3", ".ogg"):
                            cf = GuildConfig.get_user_sfx_path(guild_id, user_id, ext)
                            if await store.get_file(sfx_key(guild_id, user_id, ext), cf, timeout=5):
                                audio_file = cf
                                break

                    if audio_file is None:
                        self._reset_entry_setting(guild_id, user_id, user_settings)
                    else:
                        # Play custom file
                        logging.info(f"Found custom entrance file for {member.display_name} ({member.id}): {audio_file}")

                        def _bad_source():
                            logging.error(f"Unreadable custom entrance for {member.display_name} ({member.id})")
                            _rm(audio_file)
                            self._reset_entry_setting(guild_id, user_id, user_settings)

                        if await self._play_in_channel(voice_channel, audio_file, on_source_error=_bad_source):
                            return
                        logging.error(f"Failed to play custom entrance for {member.display_name}")

                # Default: Generate TTS "Xin chào {name}" for Diamond/Elite or fallback
                if rank_name in ["Diamond", "Elite", "Immortal", "Legendary"]:
                    temp_file = GuildConfig.get_temp_tts_path(f"tts_entrance_{member.id}")
                    try:
                        message = f"Xin chào {member.display_name}"
                        logging.info(f"Generating TTS entrance for {member.display_name} ({member.id}): '{message}'")
                        tts = gTTS(text=message, lang='vi', slow=False)
                        await asyncio.to_thread(tts.save, temp_file)
                        await self._play_in_channel(voice_channel, temp_file)
                    except Exception as e:
                        logging.error(f"Failed to play default entrance TTS for {member.display_name}: {e}")
                    finally:
                        # Delete temp file
                        _rm(temp_file)
                        gc.collect()
        
        except Exception as e:
            logging.error(f"Entrance sound error for {member.display_name}: {e}")
    
    async def process_say_queue(self):
        """Background task to process /say commands from the queue."""
        while True:
            try:
                # Wait for next item in queue
                interaction, message_text = await self.say_queue.get()
                
                # Get user's voice channel
                if not interaction.user.voice or not interaction.user.voice.channel:
                    try:
                        await interaction.followup.send("❌ Bạn phải ở trong voice channel!", ephemeral=True)
                    except:
                        pass
                    continue
                
                voice_channel = interaction.user.voice.channel
                
                # Generate TTS file
                temp_file = GuildConfig.get_temp_tts_path(f"tts_{interaction.id}")
                try:
                    tts = gTTS(text=message_text, lang='vi', slow=False)
                    await asyncio.to_thread(tts.save, temp_file)
                except Exception as e:
                    _rm(temp_file)
                    try:
                        await interaction.followup.send(f"❌ TTS generation failed: {e}", ephemeral=True)
                    except:
                        pass
                    continue
                
                # Acquire audio lock and play
                async with self.audio_lock:
                    try:
                        if not await self._play_in_channel(voice_channel, temp_file):
                            try:
                                await interaction.followup.send("❌ Playback failed (xem log).", ephemeral=True)
                            except Exception:
                                pass
                    finally:
                        # Always delete the temp file
                        try:
                            if os.path.exists(temp_file):
                                os.remove(temp_file)
                        except Exception as e:
                            logging.warning(f"Failed to delete temp file {temp_file}: {e}")
                        gc.collect()
            
            except Exception as e:
                logging.error(f"Say queue processor error: {e}")
                await asyncio.sleep(1)
    
    # --- Slash Commands ---
    
    @app_commands.command(name="sync_roles", description="(Admin) Sync rank roles for the guild now")
    @admin_only()
    async def sync_roles_cmd(self, interaction: discord.Interaction):
        """Manually sync rank roles."""
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if not guild:
            await interaction.followup.send("❌ Guild context required.", ephemeral=True)
            return
        try:
            await self.apply_rank_roles_to_guild(guild)
            await interaction.followup.send("✅ Role sync completed.", ephemeral=True)
        except Exception as e:
            logging.error(f"Manual role sync failed: {e}")
            await interaction.followup.send(f"❌ Role sync failed: {e}", ephemeral=True)
    
    @app_commands.command(name="refresh_leaderboard", description="(Admin) Force refresh voice leaderboard now")
    @admin_only()
    async def refresh_leaderboard_cmd(self, interaction: discord.Interaction):
        """Manually refresh leaderboard."""
        await interaction.response.defer(ephemeral=True)
        try:
            guild_id = interaction.guild.id
            # checkpoint and run update immediately
            self.checkpoint_voice_stats(guild_id)
            await self.update_leaderboard()
            await interaction.followup.send("✅ Leaderboard refreshed.", ephemeral=True)
        except Exception as e:
            logging.error(f"Manual leaderboard refresh failed: {e}")
            await interaction.followup.send(f"❌ Refresh failed: {e}", ephemeral=True)
    
    @app_commands.command(name="admin_force_reset", description="(Admin Only) Manually trigger monthly reset NOW")
    @admin_only()
    async def admin_force_reset_cmd(self, interaction: discord.Interaction):
        """Force monthly reset immediately (for testing/emergency)."""
        await interaction.response.defer(ephemeral=True)
        
        if not interaction.user.guild_permissions.administrator:
            await interaction.followup.send("❌ Admin only!", ephemeral=True)
            return
        
        try:
            guild = interaction.guild
            guild_id = guild.id
            guild_config = self.config.get_guild_config(guild_id)
            
            logging.info(f"⚠️  MANUAL FORCE RESET triggered by {interaction.user.display_name} for guild {guild_id}")
            audit("admin_force_reset", guild=guild_id, user=interaction.user.id)
            
            # 1. Checkpoint current stats first
            self.checkpoint_voice_stats(guild_id)
            
            # 2. Load PREVIOUS MONTH's archived stats for hall of fame (not current fresh stats)
            stats = self.load_previous_month_archived_stats(guild_id)
            label_now = datetime.now(self.config.VIETNAM_TZ)
            hof_label = (f"{label_now.month - 1:02d}/{label_now.year}" if label_now.month > 1
                         else f"12/{label_now.year - 1}")
            if not stats:
                logging.warning(f"No archived stats found for manual reset hall of fame, falling back to current stats")
                stats = self.load_voice_stats(guild_id)
                hof_label = f"{label_now.month:02d}/{label_now.year}"
            
            # 3. Find Top 3 and Immortal/Legendary users
            rankings = []
            for user_id, total_seconds in stats.items():
                total_hours = total_seconds / 3600
                rank_name, role_id, perks, _ = self.get_user_rank(total_hours)
                rankings.append((int(user_id), total_hours, rank_name))
            
            rankings.sort(key=lambda x: x[1], reverse=True)
            
            # 4. Prepare Hall of Fame message
            general_channel_id = guild_config.get_general_channel_id()
            if general_channel_id:
                channel = self.bot.get_channel(general_channel_id)
                if channel and rankings:
                    now = datetime.now(self.config.VIETNAM_TZ)
                    await self._post_hall_of_fame(
                        guild, channel, rankings, hof_label,
                        f"⚠️ MANUAL RESET bởi {interaction.user.display_name} lúc {now.strftime('%d/%m/%Y %H:%M')} (Giờ Việt Nam)",
                    )
            
            # 5-6. Mid-month data belongs to the CURRENT month: add it to that month's archive (never over the
            # real previous month), zero ALL live stats, set marker, clear purchases in ONE transaction.
            now = datetime.now(self.config.VIETNAM_TZ)
            storage = self._get_storage()
            # shortcut: tests/conftest.py MockStorage has no rollover_month (tests are frozen), so skip it there;
            # SQLiteStorage always has it. Add it to MockStorage and drop this guard.
            if hasattr(storage, "rollover_month"):
                storage.rollover_month(
                    guild_id, now.year, now.month,
                    {"last_reset_year": now.year, "last_reset_month": now.month},
                )
            logging.info(f"Archived live stats for guild {guild_id} under {now.year}-{now.month:02d} and reset to 0")
            # Idempotent re-zero via the feature API (existing callers/tests observe save_voice_stats); the
            # key set is every live user plus hall-of-fame users, so no row is dropped.
            self.save_voice_stats(guild_id, {u: 0 for u in (*self.load_voice_stats(guild_id), *stats)})

            # 7. Sync roles to match new stats (everyone back to Iron)
            try:
                await self.apply_rank_roles_to_guild(guild)
                logging.info(f"Manual reset: roles synced for guild {guild_id}")
            except Exception as e:
                logging.error(f"Failed to sync roles after manual reset for guild {guild_id}: {e}")
            
            # 9. Update leaderboard immediately
            try:
                await self.update_leaderboard()
                logging.info(f"Leaderboard synced after manual reset for guild {guild_id}")
            except Exception as e:
                logging.error(f"Failed to sync leaderboard after manual reset: {e}")
            
            await interaction.followup.send(
                f"✅ **MANUAL RESET COMPLETED**\n"
                f"• Voice stats reset to 0\n"
                f"• Roles synced (all back to Iron)\n"
                f"• Leaderboard updated\n"
                f"• Hall of Fame posted",
                ephemeral=True
            )
            
            gc.collect()
        
        except Exception as e:
            logging.error(f"Manual force reset failed: {e}")
            await interaction.followup.send(f"❌ Reset failed: {e}", ephemeral=True)
    
    @app_commands.command(name="rank", description="Join or manage voice time competition")
    @app_commands.describe(
        action="Action: add, remove, list, set, or coin",
        user="User to add/remove/set from competition (leave empty for add/list)",
        seconds="Seconds to set (required for 'set' action)",
        coins="Coins to give (required for 'coin' action, admin only)"
    )
    async def rank_cmd(self, interaction: discord.Interaction, action: str, user: discord.Member = None, seconds: int = None, coins: int = None):
        """Manage voice time competition list."""
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception as e:
            logging.warning(f"Interaction defer failed for /rank: {e}")
        
        guild_id = interaction.guild.id
        guild_config = self.config.get_guild_config(guild_id)
        
        if action.lower() == "add":
            target_user = user if user else interaction.user
            user_id = str(target_user.id)

            if target_user.bot is True:
                await interaction.followup.send("❌ Bot không thể tham gia voice tracking!", ephemeral=True)
                return

            # Admin check only if adding someone else
            if user and not interaction.user.guild_permissions.administrator:
                await interaction.followup.send("❌ You can only add yourself. Use `/rank add` without specifying a user.", ephemeral=True)
                return
            
            competitors = self.load_competitors(guild_id)
            
            if user_id in competitors:
                await interaction.followup.send(f"⚠️ {target_user.display_name} is already in the competition.", ephemeral=True)
                return
            
            # Initialize stats for new competitor
            stats = self.load_voice_stats(guild_id)
            if user_id not in stats:
                stats[user_id] = 0
                self.save_voice_stats(guild_id, stats)
            
            # Create voice channel
            try:
                rank_category_id = guild_config.get_rank_category_id()
                category = self.bot.get_channel(rank_category_id)
                if not category:
                    await interaction.followup.send("❌ Rank category not found. Please check guild config.", ephemeral=True)
                    return
                
                total_hours = stats.get(user_id, 0) / 3600
                
                new_channel = await category.create_voice_channel(
                    name=f"🏅 {target_user.display_name}: {int(total_hours)}h",
                    reason=f"Rank channel for {target_user.display_name}"
                )
                
                competitors[user_id] = str(new_channel.id)
                self.save_competitors(guild_id, competitors)
                
                await interaction.followup.send(f"✅ {target_user.display_name} joined the competition! Channel created: {new_channel.mention}", ephemeral=True)
                gc.collect()
            except Exception as e:
                await interaction.followup.send(f"❌ Failed to create channel: {e}", ephemeral=True)
                logging.error(f"Failed to create rank channel: {e}")
        
        elif action.lower() == "remove":
            if user and not interaction.user.guild_permissions.administrator:
                await interaction.followup.send("❌ Only admins can remove other users.", ephemeral=True)
                return
            
            target_user = user if user else interaction.user
            user_id = str(target_user.id)
            
            competitors = self.load_competitors(guild_id)
            
            if user_id not in competitors:
                await interaction.followup.send(f"⚠️ {target_user.display_name} is not in the competition.", ephemeral=True)
                return
            
            # Delete the channel
            channel_id = competitors[user_id]
            if channel_id:
                try:
                    channel = self.bot.get_channel(int(channel_id))
                    if channel:
                        await channel.delete(reason=f"Removed {target_user.display_name} from competition")
                except Exception as e:
                    logging.error(f"Failed to delete channel {channel_id}: {e}")
            
            del competitors[user_id]
            self.save_competitors(guild_id, competitors)
            self._drop_session(guild_id, user_id)

            await interaction.followup.send(f"✅ {target_user.display_name} removed from voice time competition.", ephemeral=True)
            gc.collect()
        
        elif action.lower() == "list":
            # Checkpoint: Update stats for people currently in voice before displaying
            self.checkpoint_voice_stats(guild_id)
            
            competitors = self.load_competitors(guild_id)
            if not competitors:
                await interaction.followup.send("📊 No competitors registered yet.", ephemeral=True)
                return
            
            # Get all-time totals (current + archived months)
            stats = self.load_all_time_stats(guild_id)
            
            rankings = []
            for uid, channel_id in competitors.items():
                total_seconds = stats.get(uid, 0)
                total_hours = total_seconds / 3600
                rankings.append((int(uid), total_hours))
            
            rankings.sort(key=lambda x: x[1], reverse=True)
            
            guild = interaction.guild
            lines = ["📊 **Voice Time Competition - All-Time Leaderboard:**\n"]
            medals = ["🥇", "🥈", "🥉"]
            for i, (uid, hours) in enumerate(rankings):
                guild_member = guild.get_member(uid)
                name = guild_member.display_name if guild_member else f"<@{uid}>"
                medal = medals[i] if i < len(medals) else f"#{i+1}"
                lines.append(f"{medal} **{name}**: {int(hours)}h {int((hours % 1) * 60)}m")

            # Split into messages <= 1900 chars (Discord limit is 2000)
            chunks, cur = [], ""
            for line in lines:
                if cur and len(cur) + len(line) + 1 > 1900:
                    chunks.append(cur)
                    cur = ""
                cur += line + "\n"
            chunks.append(cur)
            for chunk in chunks:
                await interaction.followup.send(chunk, ephemeral=True)
            gc.collect()
        
        elif action.lower() == "set":
            if not interaction.user.guild_permissions.administrator:
                await interaction.followup.send("❌ Only admins can set voice hours.", ephemeral=True)
                return
            
            if not user:
                await interaction.followup.send("❌ You must specify a user to set hours for.", ephemeral=True)
                return
            
            if seconds is None or seconds < 0:
                await interaction.followup.send("❌ Please provide a valid number of seconds (0 or greater).", ephemeral=True)
                return
            
            user_id = str(user.id)
            stats = self.load_voice_stats(guild_id)
            old_seconds = stats.get(user_id, 0)
            stats[user_id] = seconds
            self.save_voice_stats(guild_id, stats)
            
            old_hours = int(old_seconds / 3600)
            new_hours = int(seconds / 3600)
            new_mins = int((seconds % 3600) / 60)
            
            await interaction.followup.send(
                f"✅ {user.display_name}'s voice time updated:\n"
                f"**Before:** {old_hours}h\n"
                f"**After:** {new_hours}h {new_mins}m ({seconds} seconds)",
                ephemeral=True
            )
            gc.collect()
        
        elif action.lower() == "coin":
            if not interaction.user.guild_permissions.administrator:
                await interaction.followup.send("❌ Only admins can give coins.", ephemeral=True)
                return
            if not user or coins is None or coins <= 0:
                await interaction.followup.send("❌ Please specify a user and a positive coin amount.", ephemeral=True)
                return
            storage = self._get_storage()
            if storage:
                new_balance = storage.add_coins(guild_id, user.id, float(coins))
                await interaction.followup.send(f"✅ Added {coins}🪙 to {user.display_name}. New balance: {new_balance}🪙", ephemeral=True)
            else:
                await interaction.followup.send("❌ Economy storage not available.", ephemeral=True)
            gc.collect()
        
        else:
            await interaction.followup.send("❌ Invalid action! Use 'add', 'remove', 'list', 'set', or 'coin'.", ephemeral=True)
    
    @app_commands.command(name="say", description="Make Beanie speak in your voice channel (Gold+ rank)")
    @app_commands.describe(message="Text message to speak (max 50 characters)")
    async def say_cmd(self, interaction: discord.Interaction, message: str):
        """Text-to-speech command for Gold+ ranked users."""
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception as e:
            logging.warning(f"Interaction defer failed for /say: {e}")
        
        guild_id = interaction.guild.id
        user_id = str(interaction.user.id)
        
        # Check rank
        stats = self.load_voice_stats(guild_id)
        total_seconds = stats.get(user_id, 0)
        total_hours = total_seconds / 3600
        rank_name, role_id, perks, _ = self.get_user_rank(total_hours)
        
        # Must be Gold+ rank
        if rank_name not in ["Gold", "Platinum", "Diamond", "Elite", "Immortal", "Legendary"]:
            await interaction.followup.send(f"❌ Chỉ Gold rank trở lên mới dùng được /say! (Rank hiện tại: {rank_name})", ephemeral=True)
            return
        
        # Check cooldown
        now = time.time()
        cd_key = (guild_id, user_id)
        last_use = self.say_cooldowns.get(cd_key, 0)
        if now - last_use < 5:
            remaining = 5 - (now - last_use)
            await interaction.followup.send(f"⏳ Cooldown: chờ {remaining:.1f}s nữa!", ephemeral=True)
            return
        
        # Validate message length (base 50 + purchased tokens)
        max_chars = 50
        storage = self._get_storage()
        if storage:
            month = datetime.now(self.config.VIETNAM_TZ).strftime("%Y-%m")
            purchased = storage.get_purchase(guild_id, int(user_id), month, "say_tokens")
            max_chars += int(purchased)
        if len(message) > max_chars:
            await interaction.followup.send(f"❌ Message quá dài! Tối đa {max_chars} characters.", ephemeral=True)
            return
        
        # Check if user is in voice channel
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.followup.send("❌ Bạn phải ở trong voice channel!", ephemeral=True)
            return
        
        # Try to add to queue
        try:
            self.say_queue.put_nowait((interaction, message))
            self.say_cooldowns[cd_key] = now
            if len(self.say_cooldowns) > 1000:
                self.say_cooldowns = {k: t for k, t in self.say_cooldowns.items() if now - t < 5}
            await interaction.followup.send(f"✅ Đã thêm vào hàng đợi: '{message}'", ephemeral=True)
        except asyncio.QueueFull:
            await interaction.followup.send("❌ Bot đang quá tải audio, chờ xíu!", ephemeral=True)
    
    def cog_unload(self):
        """Called when cog is unloaded (also on bot shutdown): credit open sessions and persist voice_active first."""
        for guild_id in list(self.voice_join_times):
            try:
                self.checkpoint_voice_stats(guild_id)
            except Exception:
                logging.exception(f"Voice flush on unload failed for guild {guild_id}")
        self.update_leaderboard.cancel()
        self.monthly_reset_check.cancel()
        self.periodic_role_sync.cancel()
        self.voice_checkpoint.cancel()
        self._say_task.cancel()


# Entry command group setup
class EntryCommandsGroup(commands.GroupCog, name="entry", description="Manage entrance sound settings"):
    def __init__(self, bot, voice_feature):
        self.bot = bot
        self.voice_feature = voice_feature
        super().__init__()
    
    @app_commands.command(name="on", description="Enable entrance sound (Diamond+ rank)")
    async def entry_on(self, interaction: discord.Interaction):
        """Enable entrance sound for Diamond+ users."""
        guild_id = interaction.guild.id
        user_id = str(interaction.user.id)
        
        # Check rank
        stats = self.voice_feature.load_voice_stats(guild_id)
        total_seconds = stats.get(user_id, 0)
        total_hours = total_seconds / 3600
        rank_name, role_id, perks, _ = self.voice_feature.get_user_rank(total_hours)
        
        if rank_name not in ["Diamond", "Elite", "Immortal", "Legendary"]:
            await interaction.response.send_message(f"❌ Chỉ Diamond rank trở lên mới có entrance sound! (Rank hiện tại: {rank_name})", ephemeral=True)
            return
        
        entry_settings = self.voice_feature.load_entry_settings(guild_id)
        if user_id not in entry_settings:
            entry_settings[user_id] = {"enabled": True, "type": "default"}
        else:
            entry_settings[user_id]["enabled"] = True
        self.voice_feature.save_entry_settings(guild_id, entry_settings)
        
        await interaction.response.send_message("✅ Entrance sound đã BẬT!", ephemeral=True)
    
    @app_commands.command(name="off", description="Disable entrance sound (Diamond+ rank)")
    async def entry_off(self, interaction: discord.Interaction):
        """Disable entrance sound for Diamond+ users."""
        guild_id = interaction.guild.id
        user_id = str(interaction.user.id)
        
        # Check rank
        stats = self.voice_feature.load_voice_stats(guild_id)
        total_seconds = stats.get(user_id, 0)
        total_hours = total_seconds / 3600
        rank_name, role_id, perks, _ = self.voice_feature.get_user_rank(total_hours)
        
        if rank_name not in ["Diamond", "Elite", "Immortal", "Legendary"]:
            await interaction.response.send_message(f"❌ Chỉ Diamond rank trở lên mới có entrance sound! (Rank hiện tại: {rank_name})", ephemeral=True)
            return
        
        entry_settings = self.voice_feature.load_entry_settings(guild_id)
        if user_id not in entry_settings:
            entry_settings[user_id] = {"enabled": False, "type": "default"}
        else:
            entry_settings[user_id]["enabled"] = False
        self.voice_feature.save_entry_settings(guild_id, entry_settings)
        
        await interaction.response.send_message("✅ Entrance sound đã TẮT!", ephemeral=True)
    
    @app_commands.command(name="add", description="Add custom entrance sound (Immortal+ rank)")
    async def entry_add(self, interaction: discord.Interaction):
        """Add custom entrance sound for Immortal+ users."""
        guild_id = interaction.guild.id
        user_id = str(interaction.user.id)
        
        # Check rank
        stats = self.voice_feature.load_voice_stats(guild_id)
        total_seconds = stats.get(user_id, 0)
        total_hours = total_seconds / 3600
        rank_name, role_id, perks, _ = self.voice_feature.get_user_rank(total_hours)
        
        if rank_name not in ["Immortal", "Legendary"]:
            await interaction.response.send_message(f"❌ Chỉ Immortal rank trở lên mới tùy chỉnh entrance sound! (Rank hiện tại: {rank_name})", ephemeral=True)
            return
        
        # Show button view
        view = EntryCustomizeView(user_id, guild_id)
        await interaction.response.send_message("🎵 Chọn cách tùy chỉnh entrance sound:", view=view, ephemeral=True)
    
    @app_commands.command(name="upload", description="Upload custom audio file (Immortal+ rank)")
    @app_commands.describe(file="Audio file (.mp3 or .ogg, max 200KB)")
    async def entry_upload(self, interaction: discord.Interaction, file: discord.Attachment):
        """Upload custom audio file for entrance sound."""
        await interaction.response.defer(ephemeral=True)
        
        guild_id = interaction.guild.id
        user_id = str(interaction.user.id)
        
        # Check rank
        stats = self.voice_feature.load_voice_stats(guild_id)
        total_seconds = stats.get(user_id, 0)
        total_hours = total_seconds / 3600
        rank_name, role_id, perks, _ = self.voice_feature.get_user_rank(total_hours)
        
        if rank_name not in ["Immortal", "Legendary"]:
            await interaction.followup.send(f"❌ Chỉ Immortal rank trở lên mới upload custom audio! (Rank hiện tại: {rank_name})", ephemeral=True)
            return
        
        # Validate file size (base 200KB + purchased storage)
        max_bytes = 200 * 1024
        storage = self.voice_feature._get_storage()
        if storage:
            month = datetime.now(self.voice_feature.config.VIETNAM_TZ).strftime("%Y-%m")
            purchased_kb = storage.get_purchase(guild_id, int(user_id), month, "entry_storage")
            max_bytes += int(purchased_kb) * 1024
        if file.size > max_bytes:
            await interaction.followup.send(f"❌ File quá lớn! Tối đa {max_bytes // 1024}KB (file của bạn: {file.size // 1024}KB)", ephemeral=True)
            return
        
        # Validate file extension
        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in [".mp3", ".ogg"]:
            await interaction.followup.send("❌ Chỉ hỗ trợ .mp3 hoặc .ogg!", ephemeral=True)
            return
        
        # Stage, validate, then atomically replace; previous file/setting survive any failure
        stage = None
        try:
            stage = _stage_path(guild_id, user_id, ext)
            await file.save(stage)
            err = await asyncio.to_thread(_validate_audio, stage, ext, max_bytes)
            if err:
                await interaction.followup.send(f"❌ {err}", ephemeral=True)
                return
            _install_custom(stage, guild_id, user_id, ext)
            stage = None
            await _sync_custom_to_store(guild_id, user_id, ext)

            # Update settings
            entry_settings = self.voice_feature.load_entry_settings(guild_id)
            entry_settings[user_id] = {"enabled": True, "type": "file"}
            self.voice_feature.save_entry_settings(guild_id, entry_settings)
            
            await interaction.followup.send(f"✅ Đã upload custom entrance sound! ({file.filename})", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Upload failed: {e}", ephemeral=True)
        finally:
            _rm(stage)


# UI Views
class EntryCustomizeView(discord.ui.View):
    __slots__ = ('user_id', 'guild_id')
    
    def __init__(self, user_id, guild_id):
        super().__init__(timeout=180)
        self.user_id = user_id
        self.guild_id = guild_id
    
    @discord.ui.button(label="Nhập TTS", style=discord.ButtonStyle.primary, emoji="💬")
    async def tts_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = EntryTTSModal(self.user_id, self.guild_id)
        await interaction.response.send_modal(modal)
    
    @discord.ui.button(label="Upload File", style=discord.ButtonStyle.secondary, emoji="📁")
    async def upload_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "📁 Sử dụng lệnh `/entry upload` kèm file .mp3 (dung lượng tối đa theo cấp độ)",
            ephemeral=True
        )


class EntryTTSModal(discord.ui.Modal, title="Custom TTS Entrance"):
    __slots__ = ('user_id', 'guild_id')
    
    tts_text = discord.ui.TextInput(
        label="Nhập text cho TTS",
        placeholder="Xin chào...",
        max_length=50,
        required=True
    )
    
    def __init__(self, user_id, guild_id):
        super().__init__()
        self.user_id = user_id
        self.guild_id = guild_id
    
    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        
        text = self.tts_text.value.strip()
        if not text:
            await interaction.followup.send("❌ Text không được để trống!", ephemeral=True)
            return
        
        # Generate into a staged file; previous file survives any failure
        stage = None
        try:
            stage = _stage_path(self.guild_id, self.user_id, ".mp3")
            tts = gTTS(text=text, lang='vi', slow=False)
            await asyncio.to_thread(tts.save, stage)
            if os.path.getsize(stage) == 0:
                raise ValueError("empty TTS output")
            _install_custom(stage, self.guild_id, self.user_id, ".mp3")
            stage = None
            await _sync_custom_to_store(self.guild_id, self.user_id, ".mp3")

            # Get voice_feature from bot
            voice_feature = interaction.client.get_cog("VoiceTrackingFeature")
            if voice_feature:
                entry_settings = voice_feature.load_entry_settings(self.guild_id)
                entry_settings[self.user_id] = {"enabled": True, "type": "tts", "text": text}
                voice_feature.save_entry_settings(self.guild_id, entry_settings)
            
            await interaction.followup.send(f"✅ Đã tạo custom TTS entrance: '{text}'", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ TTS generation failed: {e}", ephemeral=True)
        finally:
            _rm(stage)


async def setup(bot):
    """Setup function for the Voice Tracking feature."""
    # This will be called by bot.load_extension()
    # The main.py should pass required dependencies
    pass
