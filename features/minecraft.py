"""
Minecraft Server Management Feature Module for Beanie Bot
Handles Azure VM control, SSH commands, and Minecraft server management.

Everything is configured by env; with missing config the commands reply
"Minecraft chưa được cấu hình" and background tasks do not start.
"""

import asyncio
import base64
import hashlib
import logging
import os
import re
import struct
import time
from discord.ext import commands, tasks
from discord import app_commands
import discord
import paramiko
from mcstatus import JavaServer

from core.audit import audit
from core.mc_policy import check_rcon_command
from core.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)

NOT_CONFIGURED_MSG = "❌ Minecraft chưa được cấu hình."
GENERIC_ERROR_MSG = "❌ Có lỗi xảy ra khi xử lý lệnh Minecraft. Vui lòng thử lại sau."
AZURE_GET_TIMEOUT = 20
AZURE_OP_TIMEOUT = 600
MC_STATUS_TIMEOUT = 5
VM_CACHE_SECONDS = 10
_NO_MENTIONS = discord.AllowedMentions.none()
_PLAYERS_RE = re.compile(r"There are (\d+) of a max")
_STOPPED_STATES = {"inactive", "failed", "dead"}


class RconDenied(PermissionError):
    """RCON command rejected by core.mc_policy."""


class AsyncMCRcon:
    """Async RCON client for Minecraft — no signal/socket timeouts, works in any thread."""

    def __init__(self, host, password, port=25575):
        self.host = host
        self.password = password
        self.port = port
        self._reader = None
        self._writer = None

    async def __aenter__(self):
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=10
        )
        try:
            payload = self.password.encode("utf-8") + b"\x00"
            body = struct.pack("<ii", 0, 3) + payload + b"\x00"
            self._writer.write(struct.pack("<i", len(body)) + body)
            await self._writer.drain()
            raw_len = await asyncio.wait_for(self._reader.readexactly(4), timeout=10)
            pkt_len = struct.unpack("<i", raw_len)[0]
            data = await asyncio.wait_for(self._reader.readexactly(pkt_len), timeout=10)
            if struct.unpack("<i", data[:4])[0] == -1:
                raise PermissionError("RCON authentication failed (wrong password)")
        except BaseException:
            await self._close()  # __aexit__ is not called when __aenter__ raises
            raise
        return self

    async def _close(self):
        if self._writer:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass

    async def __aexit__(self, *args):
        await self._close()

    async def command(self, command):
        payload = command.encode("utf-8") + b"\x00"
        body = struct.pack("<ii", 0, 2) + payload + b"\x00"
        self._writer.write(struct.pack("<i", len(body)) + body)
        await self._writer.drain()
        raw_len = await asyncio.wait_for(self._reader.readexactly(4), timeout=10)
        pkt_len = struct.unpack("<i", raw_len)[0]
        data = await asyncio.wait_for(self._reader.readexactly(pkt_len), timeout=10)
        resp = data[8:-2]
        return resp.decode("utf-8", errors="ignore")


def _fingerprint_matches(key, expected) -> bool:
    """Compare a paramiko host key with env fingerprint (SHA256:<b64> or sha256 hex)."""
    if not expected:
        return False
    digest = hashlib.sha256(key.asbytes()).digest()
    exp = expected.strip()
    if exp.upper().startswith("SHA256:"):
        exp = exp[7:]
    if re.fullmatch(r"[0-9A-Fa-f:]{64,95}", exp):
        return exp.replace(":", "").lower() == digest.hex()
    return exp.rstrip("=") == base64.b64encode(digest).decode().rstrip("=")


class _FingerprintPolicy(paramiko.MissingHostKeyPolicy):
    """Reject every host key except the one whose sha256 matches the configured fingerprint."""

    def __init__(self, expected):
        self.expected = expected

    def missing_host_key(self, client, hostname, key):
        if not _fingerprint_matches(key, self.expected):
            raise paramiko.SSHException(f"Host key mismatch for {hostname}")


class MinecraftFeature(commands.Cog):
    def __init__(self, bot, compute_client, config):
        self.bot = bot
        self.tree = bot.tree
        self.compute_client = compute_client
        self.config = config

        # Track auto-shutdown state
        self.empty_check_count = 0
        self.last_request_channel_id = None
        self.manual_grace_until = 0

        # Abuse protection: one lock for the single MC VM, per-user cooldown / rate limit
        self._ctl_lock = asyncio.Lock()
        self._ctl_limiter = RateLimiter(1, 60, "mc-control")
        self._mc_limiter = RateLimiter(10, 60, "mc-rcon")
        self._status_limiter = RateLimiter(5, 60, "mc-status")
        self._vm_cache = None  # (monotonic ts, bool) for /status
        self._ssh_warned = False

        # Start background tasks only when Azure is configured
        if self.compute_client and self._mc_configured():
            self.auto_shutdown_check.start()

        # Load last request channel
        self._load_last_request_channel()

    # --- Config helpers ---

    def _rcon_configured(self):
        return bool(self.config.RCON_ENABLED and self.config.RCON_PASSWORD
                    and (self.config.RCON_HOST or self.config.MC_SERVER_IP))

    def ssh_configured(self):
        return bool(self.config.SSH_HOST and self.config.SSH_USER and self.config.SSH_PASSWORD
                    and self.config.MC_SSH_HOST_KEY_FINGERPRINT)

    def _mc_configured(self):
        return bool(self.compute_client or self._rcon_configured() or self.ssh_configured())

    def _load_last_request_channel(self):
        """Load last request channel from file; tolerate missing/corrupt file."""
        try:
            with open(self.config.LAST_REQUEST_CHANNEL_FILE, "r", encoding="utf-8") as f:
                self.last_request_channel_id = int(f.read().strip())
        except FileNotFoundError:
            pass
        except (ValueError, OSError, UnicodeDecodeError) as e:
            logger.warning("Ignoring unreadable last request channel file: %s", e)
            self.last_request_channel_id = None

    def _save_last_request_channel(self, channel_id):
        """Save last request channel to file."""
        try:
            self.last_request_channel_id = channel_id
            os.makedirs(os.path.dirname(self.config.LAST_REQUEST_CHANNEL_FILE) or ".", exist_ok=True)
            with open(self.config.LAST_REQUEST_CHANNEL_FILE, "w", encoding="utf-8") as f:
                f.write(str(channel_id))
        except Exception as e:
            logger.warning("Could not persist last request channel: %s", e)

    @staticmethod
    async def _to_thread(fn, *args, timeout):
        """Run blocking SDK call off the event loop with a hard timeout."""
        return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=timeout)

    # --- Azure & SSH Helpers (blocking; call via _to_thread) ---

    def _azure_status_text(self):
        vm = self.compute_client.virtual_machines.get(
            self.config.AZURE_RESOURCE_GROUP,
            self.config.AZURE_VM_NAME,
            expand='instanceView'
        )
        for s in vm.instance_view.statuses:
            if str(s.code).startswith("PowerState/"):
                return s.display_status
        raise RuntimeError("PowerState not found")

    def azure_start_vm(self):
        """Start Azure VM."""
        if not self.compute_client:
            raise RuntimeError("Azure not configured")
        self.compute_client.virtual_machines.begin_start(
            self.config.AZURE_RESOURCE_GROUP,
            self.config.AZURE_VM_NAME
        ).wait()

    def azure_stop_vm(self, shutdown_confirmed=False):
        """Deallocate Azure VM. Refuses unless Minecraft shutdown was positively confirmed."""
        if not shutdown_confirmed:
            raise RuntimeError("Refusing to deallocate VM: Minecraft shutdown not confirmed")
        if not self.compute_client:
            raise RuntimeError("Azure not configured")
        self.compute_client.virtual_machines.begin_deallocate(
            self.config.AZURE_RESOURCE_GROUP,
            self.config.AZURE_VM_NAME
        ).wait()

    def vm_is_running(self):
        """Tri-state: True running, False not running, None unknown/error."""
        if not self.compute_client:
            return None
        try:
            return "running" in self._azure_status_text().lower()
        except Exception:
            logger.warning("vm_is_running: Azure query failed", exc_info=True)
            return None

    async def async_vm_is_running(self, cached=False):
        """Tri-state. cached=True reuses a known (non-None) answer for VM_CACHE_SECONDS."""
        if cached and self._vm_cache and time.monotonic() - self._vm_cache[0] < VM_CACHE_SECONDS:
            return self._vm_cache[1]
        try:
            val = await self._to_thread(self.vm_is_running, timeout=AZURE_GET_TIMEOUT)
        except Exception:
            logger.warning("async_vm_is_running timed out/failed", exc_info=True)
            return None
        self._vm_cache = (time.monotonic(), val) if val is not None else None
        return val

    def _ssh_run(self, command, timeout=10):
        """Run SSH command. Returns (ok, stdout, stderr); ok only if command actually executed."""
        if not self.ssh_configured():
            if not self._ssh_warned:
                self._ssh_warned = True
                logger.warning("SSH disabled: need SSH_HOST/SSH_USER/SSH_PASSWORD/MC_SSH_HOST_KEY_FINGERPRINT")
            return False, "", "SSH disabled"
        c = paramiko.SSHClient()
        try:
            c.set_missing_host_key_policy(_FingerprintPolicy(self.config.MC_SSH_HOST_KEY_FINGERPRINT))
            c.connect(
                hostname=self.config.SSH_HOST,
                username=self.config.SSH_USER,
                password=self.config.SSH_PASSWORD,
                timeout=timeout,
                banner_timeout=timeout,
                auth_timeout=timeout,
                look_for_keys=False,
                allow_agent=False,
            )
            stdin, stdout, stderr = c.exec_command(command, timeout=timeout)
            stdout.channel.settimeout(timeout)
            out = stdout.read().decode(errors='ignore')
            err = stderr.read().decode(errors='ignore')
            return True, out, err
        except Exception as e:
            logger.warning("SSH command failed: %s: %s", type(e).__name__, e)
            return False, "", str(e)
        finally:
            c.close()

    def ssh_command(self, command, timeout=10):
        """Execute SSH command; returns output text (error text on failure)."""
        ok, out, err = self._ssh_run(command, timeout)
        if not ok:
            return err
        return out + "\nERR:\n" + err if err else out

    def wait_for_mc_shutdown(self, max_wait=None, poll_interval=None, graceful_stop_sent=False):
        """True ONLY when Minecraft is positively confirmed stopped, within max_wait seconds.

        Via SSH: command executed and systemd state is inactive/failed/dead.
        Without SSH: after a successful graceful `stop`, 3 consecutive offline mcstatus polls
        spanning >= 30 s (non-network errors count as unknown and reset the streak).
        Errors, 'activating', 'deactivating', timeouts => False.
        """
        if max_wait is None:
            max_wait = self.config.SHUTDOWN_MAX_WAIT
        if poll_interval is None:
            poll_interval = self.config.SHUTDOWN_POLL_INTERVAL

        deadline = time.monotonic() + max_wait
        use_ssh = self.ssh_configured()
        if not use_ssh and not (graceful_stop_sent and self.config.MC_SERVER_IP):
            return False

        offline_streak, offline_since = 0, None
        while True:
            try:
                if use_ssh:
                    ok, out, _ = self._ssh_run('sudo systemctl is-active minecraft.service', timeout=5)
                    if ok and out.strip().lower() in _STOPPED_STATES:
                        return True
                else:
                    try:
                        JavaServer.lookup(self.config.MC_SERVER_IP, timeout=3).status()
                        offline_streak, offline_since = 0, None  # still answering
                    except OSError:  # refused/timeout/unreachable = offline
                        now = time.monotonic()
                        offline_since = now if offline_since is None else offline_since
                        offline_streak += 1
                        if offline_streak >= 3 and now - offline_since >= 30:
                            return True
                    except Exception:  # anything else = unknown, not offline
                        offline_streak, offline_since = 0, None
                        raise
            except Exception:
                logger.warning("wait_for_mc_shutdown poll error", exc_info=True)
            if time.monotonic() + poll_interval >= deadline:
                return False
            time.sleep(poll_interval)

    async def _rcon_raw(self, command, timeout=10):
        """Internal RCON (bot-issued fixed commands: list/stop). NOT policy-checked."""
        if not self._rcon_configured():
            raise RuntimeError("RCON not configured")
        host = self.config.RCON_HOST or self.config.MC_SERVER_IP
        async with AsyncMCRcon(host, self.config.RCON_PASSWORD, port=self.config.RCON_PORT) as rcon:
            return await asyncio.wait_for(rcon.command(command), timeout=timeout)

    async def async_rcon_command(self, command, timeout=10, user_id=None, guild_id=None):
        """Execute user-supplied RCON command (policy-checked). Raises RconDenied if blocked."""
        ok, reason = check_rcon_command(command)
        if not ok:
            audit("mc_rcon", user=user_id, guild=guild_id, cmd=command, result="denied", reason=reason)
            raise RconDenied(reason)
        normalized = " ".join(command.strip().lstrip("/").split())
        logger.info("mc_rcon user=%s guild=%s cmd=%s", user_id, guild_id, normalized)
        audit("mc_rcon", user=user_id, guild=guild_id, cmd=normalized, result="allowed")
        return await self._rcon_raw(normalized, timeout=timeout)

    async def _mc_status(self, timeout=MC_STATUS_TIMEOUT):
        if not self.config.MC_SERVER_IP:
            raise RuntimeError("MC_SERVER_IP not configured")
        return await self._to_thread(
            lambda: JavaServer.lookup(self.config.MC_SERVER_IP, timeout=timeout).status(),
            timeout=timeout + 2,
        )

    async def _rcon_player_count(self, timeout=5):
        """Player count via internal RCON 'list'; raises on failure."""
        out = await self._rcon_raw('list', timeout=timeout)
        m = _PLAYERS_RE.search(out)
        if not m:
            raise RuntimeError("unexpected RCON 'list' reply")
        return int(m.group(1))

    async def async_get_player_count(self, timeout=5):
        """Player count or None if unknown (SSH only says active/inactive, never a count)."""
        try:
            if self._rcon_configured() and await self.async_vm_is_running():
                try:
                    return await self._rcon_player_count(timeout)
                except Exception:
                    pass
            if self.config.MC_SERVER_IP:
                try:
                    return int((await self._mc_status(timeout)).players.online)
                except Exception:
                    pass
        except Exception:
            logger.warning("async_get_player_count failed", exc_info=True)
        return None

    async def _shutdown_minecraft(self, say):
        """Graceful stop, then force kill if needed. True only if positively confirmed stopped."""
        graceful = False
        try:
            await self._rcon_raw('stop')
            graceful = True
        except Exception:
            logger.warning("RCON stop failed", exc_info=True)
        if self.ssh_configured():
            await self._to_thread(self.ssh_command, 'sudo systemctl stop minecraft.service', 20, timeout=40)
        await say("⏳ Đang chờ server lưu dữ liệu và tắt (45s)...")
        try:
            confirmed = await self._to_thread(self.wait_for_mc_shutdown, 45, 5, graceful, timeout=75)
        except Exception:
            logger.warning("wait_for_mc_shutdown failed", exc_info=True)
            confirmed = False
        if not confirmed and self.ssh_configured():
            await say("⚠️ Server có vẻ bị treo (Freeze). Đang thực hiện Force Kill (pkill)...")
            try:
                await self._to_thread(self.ssh_command, 'pkill -9 -f java', 20, timeout=40)
                await asyncio.sleep(5)
                confirmed = await self._to_thread(self.wait_for_mc_shutdown, 10, 2, graceful, timeout=40)
            except Exception:
                logger.warning("force kill flow failed", exc_info=True)
                confirmed = False
        return bool(confirmed)

    # --- Background Tasks ---

    @tasks.loop(minutes=5)
    async def auto_shutdown_check(self):
        """Check for empty server and auto-shutdown if needed."""
        try:
            for lim in (self._ctl_limiter, self._mc_limiter, self._status_limiter):
                lim.cleanup_old_users()
            if not self.compute_client or self._ctl_lock.locked():
                return
            running = await self.async_vm_is_running()
            if running is None:
                return  # unknown: do nothing
            if not running:
                self.empty_check_count = 0
                try:
                    self.auto_shutdown_check.stop()
                except Exception:
                    pass
                return

            try:
                if self._rcon_configured():
                    players = await self._rcon_player_count()
                else:
                    players = int((await self._mc_status()).players.online)
            except Exception:
                logger.warning("auto_shutdown_check: cannot read player count", exc_info=True)
                return  # unknown is not "empty"

            self.empty_check_count = self.empty_check_count + 1 if players == 0 else 0

            if self.empty_check_count < self.config.MAX_EMPTY_CHECKS:
                return

            channel = None
            try:
                if self.last_request_channel_id:
                    channel = self.bot.get_channel(self.last_request_channel_id)
            except Exception:
                channel = None
            if not channel and self.config.AUTO_SHUTDOWN_CHANNEL_ID:
                channel = self.bot.get_channel(self.config.AUTO_SHUTDOWN_CHANNEL_ID)

            async def say(msg):
                if channel:
                    await channel.send(msg)

            if self.manual_grace_until and time.time() < self.manual_grace_until:
                self.empty_check_count = 0
                return

            if not self.config.MC_SERVER_IP:
                self.empty_check_count = 0
                return
            try:
                status_mc = await self._mc_status()
            except Exception:
                await say("⚠️ Không thể track được mcstatus - hủy auto-shutdown.")
                self.empty_check_count = 0
                return
            if int(status_mc.players.online) > 0:
                self.empty_check_count = 0
                return
            await say("⚠️ Không có ai chơi trong thời gian dài, Bot sẽ tắt máy để tiết kiệm chi phí.")

            async with self._ctl_lock:
                confirmed = await self._shutdown_minecraft(say)
                if confirmed:
                    await self._to_thread(self.azure_stop_vm, True, timeout=AZURE_OP_TIMEOUT)
                    await say("💤 Đã tự động tắt máy thành công!")
                else:
                    await say("⚠️ Bot không thể xác nhận Minecraft đã tắt (kể cả sau khi Force Kill); VM sẽ KHÔNG tắt. Vui lòng kiểm tra.")
            self.empty_check_count = 0

        except Exception:
            logger.exception("auto_shutdown_check error")

    @auto_shutdown_check.before_loop
    async def _before_auto_shutdown(self):
        await self.bot.wait_until_ready()

    # --- Slash Commands ---

    async def _control_guard(self, interaction):
        """Config check + global lock + per-user cooldown for start/stop/restart. True if may proceed."""
        if not self._mc_configured():
            await interaction.followup.send(NOT_CONFIGURED_MSG)
            return False
        if self._ctl_lock.locked():
            await interaction.followup.send("⏳ Đang có thao tác khởi động/tắt server khác, vui lòng đợi.")
            return False
        ok, wait = self._ctl_limiter.is_allowed(interaction.user.id)
        if not ok:
            await interaction.followup.send(f"⏳ Bạn thao tác quá nhanh, thử lại sau {int(wait) + 1}s.")
            return False
        return True

    @app_commands.command(name="status", description="Check Azure VM and Minecraft server status")
    @app_commands.guild_only()
    async def status_cmd(self, interaction: discord.Interaction):
        """Check server status."""
        await interaction.response.defer()
        if not self._mc_configured():
            await interaction.followup.send(NOT_CONFIGURED_MSG)
            return
        allowed, wait = self._status_limiter.is_allowed(interaction.user.id)
        if not allowed:
            await interaction.followup.send(f"⏳ Bạn xem trạng thái quá nhanh, thử lại sau {int(wait) + 1}s.")
            return
        try:
            msg = ""
            if self.compute_client:
                try:
                    vm_status = await self._to_thread(self._azure_status_text, timeout=AZURE_GET_TIMEOUT)
                    msg += f"🖥️ **Azure VM:** {vm_status}\n"
                except Exception:
                    logger.warning("status: azure query failed", exc_info=True)
                    msg += "🖥️ **Azure VM:** Không lấy được trạng thái\n"
            else:
                msg += "🖥️ **Azure VM:** Not configured\n"
            players_cnt = None
            if self._rcon_configured() and await self.async_vm_is_running(cached=True):  # None/False -> skip RCON
                try:
                    players_cnt = await self._rcon_player_count()
                    msg += f"🟢 **Minecraft (RCON):** {players_cnt} players\n"
                except Exception:
                    players_cnt = None
            if players_cnt is None:
                if self.config.MC_SERVER_IP:
                    try:
                        s = await self._mc_status()
                        msg += f"🟢 **Minecraft:** Online ({s.players.online} players) — Ping {int(s.latency)}ms"
                    except Exception:
                        msg += "⚫ **Minecraft:** Offline or starting"
                else:
                    msg += "⚫ **Minecraft:** IP not configured"
            if self.last_request_channel_id:
                msg += f"\n🔔 **Requested by channel:** <#{self.last_request_channel_id}>"
            await interaction.followup.send(msg)
        except Exception:
            logger.exception("status_cmd failed")
            await interaction.followup.send(GENERIC_ERROR_MSG)

    @app_commands.command(name="start", description="Start Azure VM and Minecraft server")
    @app_commands.guild_only()
    async def start_cmd(self, interaction: discord.Interaction):
        """Start Azure VM and Minecraft server."""
        await interaction.response.defer()
        if not await self._control_guard(interaction):
            return
        if not self.compute_client:
            await interaction.followup.send(NOT_CONFIGURED_MSG)
            return
        audit("mc_control", action="start", user=interaction.user.id, guild=interaction.guild_id)
        async with self._ctl_lock:
            self._save_last_request_channel(interaction.channel_id)
            try:
                await self._start_flow(interaction)
            except Exception:
                logger.exception("start_cmd failed")
                await interaction.followup.send(GENERIC_ERROR_MSG)

    async def _start_flow(self, interaction):
        await interaction.followup.send("1️⃣ Bật Azure VM...")
        try:
            await self._to_thread(self.azure_start_vm, timeout=AZURE_OP_TIMEOUT)
        except Exception:
            logger.exception("azure_start_vm failed")
            await interaction.followup.send("❌ Lỗi khi bật VM. Vui lòng thử lại sau.")
            return

        await interaction.followup.send("✅ VM đã bật. Đợi 30s cho OS khởi động...")
        await asyncio.sleep(30)

        try:
            if not self.auto_shutdown_check.is_running():
                self.auto_shutdown_check.start()
        except Exception:
            pass

        await interaction.followup.send("2️⃣ Bật Minecraft server...")
        if self.ssh_configured():
            ok, _, _ = await self._to_thread(self._ssh_run, 'sudo systemctl start minecraft.service', 10, timeout=20)
            await interaction.followup.send("✅ Đã gửi lệnh khởi động." if ok else "⚠️ Không gửi được lệnh khởi động qua SSH.")
        else:
            await interaction.followup.send("⚠️ SSH chưa được cấu hình; không thể tự bật Minecraft service.")

        deadline = time.monotonic() + self.config.SHUTDOWN_MAX_WAIT
        while time.monotonic() < deadline:
            try:
                status_mc = await self._mc_status()
            except Exception:
                await asyncio.sleep(5)
                continue
            players_cnt = None
            if self._rcon_configured():
                try:
                    players_cnt = await self._rcon_player_count()
                except Exception:
                    players_cnt = None
            msg = "🟢 **Minecraft (RCON):** %s players" % players_cnt if players_cnt is not None else \
                f"🟢 **Minecraft:** Online ({status_mc.players.online} players) — Ping {int(status_mc.latency)}ms"
            await interaction.followup.send(msg)
            self.manual_grace_until = time.time() + (self.config.MANUAL_GRACE_MINUTES * 60)
            return
        await interaction.followup.send("⚠️ Máy chủ vẫn chưa online sau thời gian chờ; có thể server vẫn đang khởi động. Vui lòng kiểm tra lại sau.")

    @app_commands.command(name="stop", description="Stop Minecraft server and deallocate VM (Smart Force)")
    @app_commands.guild_only()
    async def stop_cmd(self, interaction: discord.Interaction):
        """Stop Minecraft server and deallocate VM."""
        await interaction.response.defer()
        if not await self._control_guard(interaction):
            return
        audit("mc_control", action="stop", user=interaction.user.id, guild=interaction.guild_id)
        async with self._ctl_lock:
            try:
                running = await self.async_vm_is_running()
                if running is None:
                    await interaction.followup.send("⚠️ Không xác định được trạng thái VM (lỗi Azure/chưa cấu hình). Không thực hiện tắt.")
                    return
                if not running:
                    await interaction.followup.send("⚫ **Azure VM:** already deallocated/offline — nothing to stop.")
                    return

                await interaction.followup.send("🛑 Đang gửi lệnh tắt server...")
                confirmed = await self._shutdown_minecraft(interaction.followup.send)
                if not confirmed:
                    await interaction.followup.send("❌ Không xác nhận được Minecraft đã tắt. VM sẽ GIỮ NGUYÊN để bạn kiểm tra.")
                    return
                await interaction.followup.send("2️⃣ Minecraft đã tắt. Đang tắt Azure VM...")
                try:
                    await self._to_thread(self.azure_stop_vm, True, timeout=AZURE_OP_TIMEOUT)
                    await interaction.followup.send("💤 Hệ thống đã tắt hoàn toàn.")
                except Exception:
                    logger.exception("azure_stop_vm failed")
                    await interaction.followup.send("❌ Lỗi khi tắt VM. Vui lòng kiểm tra lại.")
            except Exception:
                logger.exception("stop_cmd failed")
                await interaction.followup.send(GENERIC_ERROR_MSG)

    @app_commands.command(name="restart_mc", description="Restart Minecraft server only")
    @app_commands.guild_only()
    async def restart_mc_cmd(self, interaction: discord.Interaction):
        """Restart Minecraft server only."""
        await interaction.response.defer()
        if not await self._control_guard(interaction):
            return
        audit("mc_control", action="restart_mc", user=interaction.user.id, guild=interaction.guild_id)
        async with self._ctl_lock:
            try:
                running = await self.async_vm_is_running()
                if running is None:
                    await interaction.followup.send("⚠️ Không xác định được trạng thái VM. Không thực hiện restart.")
                    return
                if not running:
                    await interaction.followup.send("⚫ **Azure VM:** already deallocated/offline — nothing to restart.")
                    return

                await interaction.followup.send("🔄 Restarting Minecraft server...")
                if self.ssh_configured():
                    ok, _, _ = await self._to_thread(self._ssh_run, 'sudo systemctl restart minecraft.service', 10, timeout=20)
                    if ok:
                        self.manual_grace_until = time.time() + (self.config.MANUAL_GRACE_MINUTES * 60)
                        await interaction.followup.send("✅ Đã gửi lệnh restart.")
                    else:
                        await interaction.followup.send("⚠️ Không gửi được lệnh restart qua SSH.")
                    return

                if self._rcon_configured():
                    try:
                        await self._rcon_raw('stop')
                        await interaction.followup.send("✅ Sent RCON stop (graceful). Note: server start requires SSH access to run the start script.")
                    except Exception:
                        logger.exception("restart rcon stop failed")
                        await interaction.followup.send("⚠️ RCON stop thất bại và SSH chưa được cấu hình — không thể restart.")
                    return

                await interaction.followup.send("⚠️ Không thể thực hiện restart: SSH và RCON đều không được cấu hình.")
            except Exception:
                logger.exception("restart_mc_cmd failed")
                await interaction.followup.send(GENERIC_ERROR_MSG)

    @app_commands.command(name="mc", description="Send a command to the Minecraft server via RCON")
    @app_commands.describe(command="Minecraft command to execute (e.g. 'list', 'time set day')")
    @app_commands.guild_only()
    async def mc_cmd(self, interaction: discord.Interaction, command: str):
        """Execute a (policy-checked) Minecraft server command via RCON."""
        await interaction.response.defer()

        if not self._rcon_configured():
            await interaction.followup.send(NOT_CONFIGURED_MSG)
            return

        allowed, wait = self._mc_limiter.is_allowed(interaction.user.id)
        if not allowed:
            await interaction.followup.send(f"⏳ Bạn gửi lệnh quá nhanh, thử lại sau {int(wait) + 1}s.")
            return

        try:
            ok, reason = check_rcon_command(command)
            if not ok:
                audit("mc_rcon", user=interaction.user.id, guild=interaction.guild_id, cmd=command,
                      result="denied", reason=reason)
                await interaction.followup.send(f"🚫 {reason}", allowed_mentions=_NO_MENTIONS)
                return
            self._save_last_request_channel(interaction.channel_id)
            running = await self.async_vm_is_running()
            if running is None and self.compute_client:
                await interaction.followup.send("⚠️ Không xác định được trạng thái VM. Thử lại sau.")
                return
            if running is False:
                await interaction.followup.send("⚫ VM không chạy — không thể gửi lệnh.")
                return
            out = await self.async_rcon_command(command, timeout=10, user_id=interaction.user.id,
                                                guild_id=getattr(interaction, "guild_id", None))
            shown = command.strip().lstrip('/').replace("`", "'")[:100]
            await interaction.followup.send(f"✅ **Lệnh:** `/{shown}`\n```\n{out.replace('```', chr(39) * 3)[:1800]}\n```",
                                            allowed_mentions=_NO_MENTIONS)
        except RconDenied as e:
            await interaction.followup.send(f"🚫 {e}", allowed_mentions=_NO_MENTIONS)
        except Exception:
            logger.exception("mc_cmd failed")
            await interaction.followup.send("❌ Lỗi khi gửi lệnh tới Minecraft. Vui lòng thử lại sau.")

    def cog_unload(self):
        """Called when cog is unloaded."""
        if self.auto_shutdown_check.is_running():
            self.auto_shutdown_check.cancel()


async def setup(bot):
    """Setup function for the Minecraft feature."""
    # This will be called by bot.load_extension()
    # The main.py should pass required dependencies
    pass
