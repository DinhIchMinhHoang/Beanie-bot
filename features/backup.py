"""Daily SQLite backup to the object store (non-critical cog)."""

import asyncio
import logging
from datetime import datetime, time, timedelta, timezone

from discord.ext import commands, tasks

from core.backup import PREFIX, VN, make_backup, needs_backup
from core.object_store import get_object_store

VN_FIXED = timezone(timedelta(hours=7))  # Asia/Ho_Chi_Minh has no DST; pytz tzinfo is unsafe in tasks.loop(time=)
CATCHUP_DELAY = 60  # seconds after startup


def backup_time(hour: int) -> time:
    return time(hour=hour % 24, tzinfo=VN_FIXED)


class BackupFeature(commands.Cog):
    def __init__(self, bot, config, store=None):
        self.bot, self.config = bot, config
        self.store = store or get_object_store()
        self.daily.change_interval(time=backup_time(config.BACKUP_HOUR_VN))
        self.enabled = bool(config.BACKUP_ENABLED and self.store.configured)
        if self.enabled:
            self.daily.start()
            self.catchup.start()

    def cog_unload(self):
        self.daily.cancel()
        self.catchup.cancel()

    async def run_backup(self):
        try:
            return await make_backup(self.config.get_storage(), self.store,
                                     datetime.now(VN), self.config.BACKUP_KEEP)
        except Exception:
            logging.exception("backup run crashed")

    @tasks.loop(time=time(hour=4, tzinfo=VN_FIXED))
    async def daily(self):
        await self.run_backup()

    @tasks.loop(count=1)
    async def catchup(self):
        await asyncio.sleep(CATCHUP_DELAY)
        try:
            keys = await self.store.list(PREFIX)
            if not keys and not await self.store.ensure_bucket():
                return  # store unreachable: skip, daily run retries
            if needs_backup(keys, datetime.now(VN)):
                await self.run_backup()
        except Exception:
            logging.exception("backup catch-up failed")

    @daily.before_loop
    @catchup.before_loop
    async def _ready(self):
        await self.bot.wait_until_ready()
