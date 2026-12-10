"""
Beanie Bot - Main Entry Point
A Discord bot with AI chat, voice tracking, and Minecraft server management features
"""

import asyncio
import importlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import discord
from discord.ext import commands, tasks
from openai import AsyncOpenAI
from azure.identity import ClientSecretCredential
from azure.mgmt.compute import ComputeManagementClient

# Import configuration
from core.config import BotConfig
from core.logging_setup import setup_logging, shutdown_logging
from core.storage import resolve_base_dir


# Code root (folder containing main.py): patch_notes.json, bin/ffmpeg.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

HEARTBEAT_SECONDS = 30
AI_DRAIN_SECONDS = 5
CRITICAL_FEATURES = ("voice_track", "economy", "ai_chat")  # failing to load any of these stops the bot
FEATURE_MODULES = ("ai_chat", "minecraft", "voice_track", "channel_track", "birthday", "admin", "economy")
PRIVILEGED_INTENTS = ("members", "message_content")


# --- FFmpeg check (no auto-install: the Docker image ships ffmpeg) ---
def find_ffmpeg():
    """Path of a working ffmpeg, or None (logs a clear warning)."""
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    candidates = [
        os.getenv("FFMPEG_EXEC"),
        os.path.join(BASE_DIR, "bin", exe),
        os.path.join(os.getcwd(), "bin", exe),
        shutil.which("ffmpeg"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            try:
                result = subprocess.run([path, "-version"], capture_output=True, timeout=5, text=True)
                if result.returncode == 0:
                    logging.info("Found working ffmpeg at: %s (%s)", path, result.stdout.split("\n")[0])
                    return path
                logging.warning("FFmpeg at %s returned error code %s", path, result.returncode)
            except Exception as e:
                logging.warning("FFmpeg at %s failed to run: %s", path, e)
    logging.warning("ffmpeg NOT FOUND: voice/TTS playback will not work. "
                    "Cai ffmpeg (bin/ hoac PATH, hoac dat FFMPEG_EXEC) / Install ffmpeg (bin/, PATH or FFMPEG_EXEC).")
    return None


FFMPEG_EXEC = "ffmpeg"  # replaced in setup_hook by find_ffmpeg()


# --- Azure Setup ---
compute_client = None
if (BotConfig.AZURE_SUBSCRIPTION_ID and BotConfig.AZURE_CLIENT_ID and
    BotConfig.AZURE_CLIENT_SECRET and BotConfig.AZURE_TENANT_ID):
    try:
        _cred = ClientSecretCredential(
            tenant_id=BotConfig.AZURE_TENANT_ID,
            client_id=BotConfig.AZURE_CLIENT_ID,
            client_secret=BotConfig.AZURE_CLIENT_SECRET,
        )
        compute_client = ComputeManagementClient(_cred, BotConfig.AZURE_SUBSCRIPTION_ID)
    except Exception as e:
        logging.warning(f"Azure client init failed: {e}")


# --- External Service Setup ---
openai_client = AsyncOpenAI(
    api_key=BotConfig.OPENROUTER_API_KEY,
    base_url=BotConfig.OPENROUTER_API_BASE,
    default_headers={
        "HTTP-Referer": "https://github.com/DinhIchMinhHoang/Beanie-bot",
        "X-Title": "Beanie Bot",
    },
)


# --- Heartbeat (Docker healthcheck reads its mtime) ---
def write_heartbeat(path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(str(int(time.time())))


def remove_heartbeat(path):
    try:
        os.remove(path)
    except OSError:
        pass


@tasks.loop(seconds=HEARTBEAT_SECONDS)
async def heartbeat_loop():
    try:
        write_heartbeat(BotConfig.HEARTBEAT_FILE)  # shortcut: tiny sync write on the loop, move to_thread if the volume gets slow
    except OSError as e:
        logging.warning("Could not write heartbeat: %s", e)


# --- Bot Setup ---
async def drain_ai_queue(bot, timeout=AI_DRAIN_SECONDS):
    """Give in-flight AI chat work up to `timeout` seconds to finish."""
    cog = bot.get_cog("AIChatFeature")
    pending = {t for t in getattr(cog, "_tasks", ()) if not t.done()}
    if pending:
        await asyncio.wait(pending, timeout=timeout)


class BeanieBot(commands.Bot):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.shutting_down = False
        self.startup_done = False  # on_ready work that must run once per process
        self._closed_once = False

    async def setup_hook(self):
        """Runs once before the gateway connects: open storage, find ffmpeg, load all cogs."""
        global FFMPEG_EXEC
        FFMPEG_EXEC = find_ffmpeg() or "ffmpeg"
        try:
            await asyncio.to_thread(BotConfig.get_storage)
        except Exception:
            logging.critical("Failed to initialize SQLite storage; exiting", exc_info=True)
            sys.exit(1)
        await load_features()

    def dispatch(self, event_name, /, *args, **kwargs):
        if self.shutting_down and event_name == "message":
            return  # stop accepting new chat work while shutting down
        super().dispatch(event_name, *args, **kwargs)

    async def close(self):
        """Graceful shutdown (also reached via SIGTERM): drain AI, unload cogs (voice flush, loops cancelled),
        close storage, stop log listener, remove heartbeat. Idempotent."""
        if self._closed_once:
            return
        self._closed_once = True
        self.shutting_down = True
        logging.info("Shutting down")
        try:
            await drain_ai_queue(self)
            heartbeat_loop.cancel()
            await super().close()
        finally:
            try:
                await asyncio.to_thread(BotConfig.close_storage)
            except Exception:
                logging.exception("Storage close failed")
            remove_heartbeat(BotConfig.HEARTBEAT_FILE)
            shutdown_logging()


intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
intents.members = True
intents.voice_states = True
bot = BeanieBot(command_prefix="/", intents=intents, allowed_mentions=discord.AllowedMentions.none())
tree = bot.tree


def missing_privileged_intents(intents_obj):
    return [name for name in PRIVILEGED_INTENTS if not getattr(intents_obj, name, False)]


# --- Load Feature Modules ---
async def _add_cog(name, make, critical=False):
    """Build and add one cog. Critical failure: log traceback and exit(1); otherwise log and continue."""
    try:
        cog = make()
        await bot.add_cog(cog)
    except Exception:
        logging.error("Failed to load %s", name, exc_info=True)
        if critical:
            logging.critical("Critical feature %s failed to load; exiting", name)
            sys.exit(1)
        return None
    logging.info("Loaded %s", name)
    return cog


async def load_features():
    """Load all feature modules as cogs."""
    def voice():
        from features.voice_track import VoiceTrackingFeature
        return VoiceTrackingFeature(bot, FFMPEG_EXEC, BotConfig)

    # Voice tracking and economy must exist before AI Chat (agent tools reference them)
    voice_tracking = await _add_cog("voice_track", voice, critical=True)

    def economy():
        from features.economy import EconomyFeature
        return EconomyFeature(bot, BotConfig, voice_tracking)
    economy_cog = await _add_cog("economy", economy, critical=True)

    def ai_chat():
        from features.ai_chat import AIChatFeature
        return AIChatFeature(bot, openai_client, BotConfig, voice_tracking, economy_cog)
    await _add_cog("ai_chat", ai_chat, critical=True)

    def minecraft():
        from features.minecraft import MinecraftFeature
        return MinecraftFeature(bot, compute_client, BotConfig)
    await _add_cog("minecraft", minecraft)

    def entry_group():
        from features.voice_track import EntryCommandsGroup
        return EntryCommandsGroup(bot, voice_tracking)
    await _add_cog("entry_commands", entry_group)

    def channel_tracking():
        from features.channel_track import ChannelTrackingFeature
        return ChannelTrackingFeature(bot, BotConfig)
    await _add_cog("channel_track", channel_tracking)

    def birthday():
        from features.birthday import BirthdayFeature
        return BirthdayFeature(bot, BotConfig)
    await _add_cog("birthday", birthday)

    def admin():
        from features.admin import AdminFeature
        return AdminFeature(bot, BotConfig)
    await _add_cog("admin", admin)

    def backup():
        from features.backup import BackupFeature
        return BackupFeature(bot, BotConfig)
    await _add_cog("backup", backup)


# --- Help Command ---
@tree.command(name="help", description="Show all available commands and bot features")
async def help_command(interaction: discord.Interaction):
    """Display comprehensive help information about Beanie Bot."""

    # Split help into multiple embeds to avoid message length limit
    embeds = []

    # Embed 1: Header and Voice Tracking
    embed1 = discord.Embed(
        title="🤖 BEANIE BOT - COMMAND HELP",
        description="Complete guide to all commands and features",
        color=discord.Color.blue()
    )
    embed1.add_field(
        name="🎤 VOICE TRACKING & RANKING",
        value="Command `/rank [action]` - Manage voice time competition\n"
              "• **add** - Join the competition\n"
              "• **remove** - Leave the competition\n"
              "• **list** - View all-time leaderboard\n"
              "• **set [user] [seconds]** - Set user's voice hours (admin only)\n\n"
              "💎 **Premium Features**:\n"
              "• **Gold+**: `/say [message]` - Beanie speaks in voice\n"
              "• **Diamond+**: `/on` / `/off` - Entrance sounds\n"
              "• **Immortal+**: `/add` / `/upload` - Custom sounds",
        inline=False
    )
    embed1.add_field(
        name="📊 CHANNEL TRACKING (Admin)",
        value="Command `/channel [action]` - Track voice activity time per channel\n"
              "• **add [channel_id]** - Start tracking a voice channel\n"
              "• **remove [channel_id]** - Stop tracking a voice channel\n"
              "• **list** - View all-time total hours per channel\n"
              "• **edit [channel_id] [hours]** - Manually set channel hours (admin)\n\n"
              "⏱️ Tracks channel occupancy: Time from first user join to last user leave\n"
              "📈 Channel names automatically display: `Channel Name・XXh`",
        inline=False
    )
    embed1.add_field(
        name="🔧 Admin Commands",
        value="• `/sync_roles` - Sync rank roles for all members\n"
              "• `/refresh_leaderboard` - Force update leaderboard channels\n"
              "• `/admin_force_reset` - Manually trigger monthly reset (testing)",
        inline=False
    )
    embeds.append(embed1)

    # Embed 2: AI Chat
    embed_ai = discord.Embed(
        title="🤖 AI CHAT WITH BEANIE",
        description="Talk to the AI-powered Beanie bot",
        color=discord.Color.purple()
    )
    embed_ai.add_field(
        name="Chat Commands",
        value="• `/beanie [message]` - Chat with Beanie AI\n"
              "  → Message-based interaction with memory\n"
              "  → Beanie remembers conversation context\n"
              "  → Responds in Vietnamese or English\n\n"
              "• `/wipe` - Clear Beanie's memory (Admin only)",
        inline=False
    )
    embed_ai.add_field(
        name="⚙️ How It Works",
        value="💬 Each guild has its own memory\n"
              "⏳ 1-hour cooldown after 50 messages\n"
              "🔒 Cooldown resets memory automatically",
        inline=False
    )
    embeds.append(embed_ai)

    # Embed 3: Birthday Management
    embed2 = discord.Embed(
        title="🎂 BIRTHDAY MANAGEMENT",
        description="Admin Commands",
        color=discord.Color.magenta()
    )
    embed2.add_field(
        name="User Birthdays",
        value="• `/birthday add [user] [dd/mm]` - Register birthday\n"
              "• `/birthday list` - See all registered birthdays",
        inline=False
    )
    embed2.add_field(
        name="Announcement Channels",
        value="• `/birthday_channel set [channel]` - Set announcement channel\n"
              "• `/birthday_channel add [channel]` - Add channel\n"
              "• `/birthday_channel remove [channel]` - Remove channel\n"
              "• `/birthday_channel list` - View all channels",
        inline=False
    )
    embeds.append(embed2)

    # Embed 4: Minecraft & Features
    embed3 = discord.Embed(
        title="🎮 MINECRAFT & FEATURES",
        color=discord.Color.green()
    )
    embed3.add_field(
        name="🎮 MINECRAFT SERVER",
        value="• `/status` - Check VM and server status\n"
              "• `/start` - Start VM and launch server\n"
              "• `/stop` - Stop server and deallocate VM\n"
              "• `/restart_mc` - Restart server only",
        inline=False
    )
    embed3.add_field(
        name="✨ Features",
        value="✅ Automatic voice time tracking\n"
              "✅ Monthly leaderboard\n"
              "✅ Birthday reminders\n"
              "✅ Minecraft Azure management\n"
              "✅ Multi-guild support\n"
              "✅ Custom entrance sounds",
        inline=False
    )
    embeds.append(embed3)

    # Embed 5: Ranking System
    embed4 = discord.Embed(
        title="📊 RANKING SYSTEM",
        description="Earn ranks by spending time in voice channels",
        color=discord.Color.gold()
    )
    embed4.add_field(
        name="Ranks & Perks",
        value="1. **Iron** - Basic member\n"
              "2. **Bronze** - 20 hours\n"
              "3. **Silver** - 40 hours\n"
              "4. **Gold** - 60 hours + `/say`\n"
              "5. **Platinum** - 80 hours + `/say`\n"
              "6. **Diamond** - 100 hours + `/entry`\n"
              "7. **Elite** - 120 hours + `/entry`\n"
              "8. **Immortal** - 140 hours + custom sounds\n"
              "9. **Legendary** - 160 hours + custom sounds\n",
        inline=False
    )
    embeds.append(embed4)

    # Embed 6: Admin Manual Reset
    embed5 = discord.Embed(
        title="⚙️ MONTHLY RESET MANAGEMENT",
        description="Admin tools for voice stats reset",
        color=discord.Color.red()
    )
    embed5.add_field(
        name="⚠️ Admin Force Reset",
        value="• `/admin_force_reset` - (Admin Only) Manually trigger monthly reset immediately\n\n"
              "**What it does:**\n"
              "1️⃣ Loads previous month's archived stats\n"
              "2️⃣ Posts 'Hall of Fame' with top 3 users + elite members\n"
              "3️⃣ Resets all voice stats to 0 hours\n"
              "4️⃣ Syncs all member ranks back to Iron\n"
              "5️⃣ Updates leaderboard channels immediately\n\n"
              "📌 **Use Cases:** Testing, emergency resets, month-end adjustments",
        inline=False
    )
    embed5.set_footer(text="Type /help anytime to see this message again!")
    embeds.append(embed5)

    await interaction.response.send_message(embeds=embeds, ephemeral=True)


# --- Bot Events ---
@bot.event
async def on_command_error(ctx, error):
    """Silently ignore CommandNotFound for unregistered /commands like /beanie."""
    if isinstance(error, commands.CommandNotFound):
        return
    raise error


async def setup_guild(guild):
    """Idempotent per-guild setup (config row + Discord resources)."""
    try:
        BotConfig.ensure_guild_setup(guild.id)
        await BotConfig.ensure_guild_resources(guild)
        logging.info(f"Ensured guild setup for {guild.name} ({guild.id})")
    except Exception as e:
        logging.error(f"Failed to setup guild {guild.id}: {e}")


def cleanup_orphaned_files():
    """Startup housekeeping of temp audio files."""
    # Create sfx directory if it doesn't exist
    from core.guild_config import GuildConfig
    os.makedirs(GuildConfig.get_sfx_tmp_dir(), exist_ok=True)

    # Cleanup orphaned TTS files from previous sessions
    try:
        from core.guild_config import GuildConfig
        # tmp/ holds all temp TTS; legacy root-level tts_* leftovers too. Never custom_* or guild dirs.
        sfx_root = os.path.dirname(GuildConfig.get_sfx_tmp_dir())
        for folder, only_tts in ((GuildConfig.get_sfx_tmp_dir(), False), (sfx_root, True)):
            if not os.path.isdir(folder):
                continue
            for filename in os.listdir(folder):
                file_path = os.path.join(folder, filename)
                if not os.path.isfile(file_path) or (only_tts and not filename.startswith("tts_")):
                    continue
                try:
                    os.remove(file_path)
                    logging.info(f"Cleaned up orphaned file: {filename}")
                except Exception as e:
                    logging.warning(f"Failed to delete {filename}: {e}")
    except Exception as e:
        logging.warning(f"Failed to cleanup data/sfx folder: {e}")

    # Load feature modules: now done once in BeanieBot.setup_hook (before connect).


async def sync_commands():
    """Global command sync (+ one guild sync when GUILD_ID is set). Called once per process."""
    try:
        synced = await tree.sync()
        logging.info("Synced %d global commands.", len(synced))
        if BotConfig.GUILD_ID:
            synced_guild = await tree.sync(guild=discord.Object(id=BotConfig.GUILD_ID))
            logging.info("Synced %d commands to guild %s.", len(synced_guild), BotConfig.GUILD_ID)
        logging.info("App commands registered in tree: %s", [c.name for c in tree.get_commands()])
    except Exception as e:
        logging.warning("Command sync error: %s", e)


async def announce_startup():
    """Send startup notification to each guild's main text channel."""
    for guild in bot.guilds:
        try:
            channel = guild.system_channel or guild.text_channels[0]
            if channel:
                await channel.send("🔄 **Beanie Bot** vừa được cập nhật và khởi động lại! Mọi tính năng đã sẵn sàng. Chúc mọi người chơi vui vẻ! 🎉")
        except Exception as e:
            logging.warning(f"Failed to send startup notification for guild {guild.id}: {e}")


async def send_patch_notes():
    """Send patch notes to each guild's patch_notes_channel (deduped by a DB marker per version)."""
    patch_notes_path = os.path.join(BASE_DIR, "patch_notes.json")
    if not os.path.isfile(patch_notes_path):
        return
    try:
        with open(patch_notes_path, "r", encoding="utf-8") as f:
            patch_data = json.load(f)
    except Exception as e:
        logging.warning(f"Failed to read patch_notes.json: {e}")
        patch_data = None

    if patch_data and isinstance(patch_data, dict):
        version = patch_data.get("version", "")
        title = patch_data.get("title", "Beanie Bot Update")
        color_str = patch_data.get("color", "blue")
        fields = patch_data.get("fields", [])
        footer_text = patch_data.get("footer", "")

        color_map = {
            "blue": discord.Color.blue(),
            "gold": discord.Color.gold(),
            "red": discord.Color.red(),
            "green": discord.Color.green(),
            "purple": discord.Color.purple(),
            "orange": discord.Color.orange(),
        }
        embed_color = color_map.get(color_str, discord.Color.blue())
        if isinstance(color_str, int):
            embed_color = discord.Color(color_str)

        storage = BotConfig.get_storage()
        for guild in bot.guilds:
            try:
                guild_config = BotConfig.get_guild_config(guild.id)
                patch_channel_id = guild_config.get_patch_notes_channel_id()
                if not patch_channel_id:
                    continue
                patch_channel = guild.get_channel(patch_channel_id)
                if not patch_channel:
                    continue

                last_version = storage.get_guild_state(guild.id, "last_patch_version")
                if last_version == version:
                    continue

                embed = discord.Embed(title=title, color=embed_color)
                for field in fields:
                    embed.add_field(
                        name=field.get("name", ""),
                        value=field.get("value", ""),
                        inline=field.get("inline", False),
                    )
                if footer_text:
                    embed.set_footer(text=footer_text)

                await patch_channel.send(embed=embed)
                storage.set_guild_state(guild.id, "last_patch_version", version)
            except Exception as e:
                logging.warning(f"Failed to send patch notes for guild {guild.id}: {e}")


@bot.event
async def on_ready():
    """Called when the bot is ready. Fires again after every reconnect: only guild setup repeats."""
    logging.info(f"Logged in as {bot.user}")

    try:
        BotConfig.get_storage()
    except Exception as e:
        logging.error(f"Failed to initialize SQLite storage: {e}", exc_info=True)
        return

    for guild in bot.guilds:
        await setup_guild(guild)

    if bot.startup_done:
        return
    bot.startup_done = True  # set before any await below: a second on_ready must not re-enter

    if not heartbeat_loop.is_running():
        heartbeat_loop.start()
    cleanup_orphaned_files()
    await sync_commands()
    await announce_startup()
    await send_patch_notes()


@bot.event
async def on_guild_join(guild: discord.Guild):
    """Called when the bot joins a new guild."""
    await setup_guild(guild)
    logging.info(f"Bot joined new guild: {guild.name} ({guild.id})")


# --- --check (no Discord, no token) ---
def run_checks() -> int:
    """Offline self-test: print OK/WARN/FAIL lines, return exit code (1 if any FAIL)."""
    results = []

    def step(name, fn, warn_only=False):
        try:
            detail = fn()
            results.append((name, "OK", detail or ""))
        except Exception as e:
            results.append((name, "WARN" if warn_only else "FAIL", f"{type(e).__name__}: {e}"))

    def check_config():
        return f"{len(BotConfig.OPENROUTER_MODELS)} AI models, GUILD_ID={BotConfig.GUILD_ID}"

    def check_imports():
        for mod in FEATURE_MODULES:
            importlib.import_module(f"features.{mod}")
        return ", ".join(FEATURE_MODULES)

    def check_storage():
        from core.storage import SQLiteStorage
        with tempfile.TemporaryDirectory() as tmp:
            storage = SQLiteStorage(tmp)
            try:
                storage.load_state(1)
            finally:
                storage.close()
        return "temp SQLite opened, migrations ran"

    def check_ffmpeg():
        path = find_ffmpeg()
        if not path:
            raise RuntimeError("ffmpeg not found (voice/TTS disabled)")
        return path

    def check_data_dir():
        data_dir = os.path.join(resolve_base_dir(), "data")
        os.makedirs(data_dir, exist_ok=True)
        with tempfile.TemporaryFile(dir=data_dir):
            pass
        return data_dir

    step("config", check_config)
    step("feature imports", check_imports)
    step("storage", check_storage)
    step("ffmpeg", check_ffmpeg, warn_only=True)
    step("data dir writable", check_data_dir)
    for name, status, detail in results:
        print(f"[{status}] {name}: {detail}")
    failed = [r for r in results if r[1] == "FAIL"]
    print("CHECK FAILED" if failed else "CHECK OK")
    return 1 if failed else 0


# --- Main Entry Point ---
async def run_bot():
    async with bot:
        try:
            # discord.py 2.x run() does not handle SIGTERM; docker stop sends it.
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, lambda: asyncio.ensure_future(bot.close()))
        except (NotImplementedError, RuntimeError, AttributeError):
            pass  # Windows: Ctrl+C -> KeyboardInterrupt -> task cancel -> async with exit -> close()
        await bot.start(BotConfig.DISCORD_TOKEN)


def main():
    if "--check" in sys.argv[1:]:
        sys.exit(run_checks())
    setup_logging(resolve_base_dir())
    if not BotConfig.DISCORD_TOKEN:
        logging.critical("DISCORD_TOKEN is not set; exiting")
        shutdown_logging()
        sys.exit(1)
    missing = missing_privileged_intents(bot.intents)
    if missing:
        logging.warning("Bot intents lack %s: features will break / thieu intents %s", missing, missing)
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        pass
    except discord.PrivilegedIntentsRequired:
        logging.critical(
            "Privileged intents chua duoc bat. Vao Discord Developer Portal > Bot > Privileged Gateway Intents "
            "va bat: SERVER MEMBERS INTENT, MESSAGE CONTENT INTENT. / "
            "Privileged intents are not enabled: enable 'Server Members Intent' and 'Message Content Intent' "
            "(members, message_content) in the Developer Portal, then restart.")
        shutdown_logging()
        sys.exit(1)
    shutdown_logging()


if __name__ == "__main__":
    main()
