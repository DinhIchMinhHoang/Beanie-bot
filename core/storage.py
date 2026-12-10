"""SQLite-backed persistence for Beanie Bot."""

import asyncio
import concurrent.futures
import contextlib
import functools
import json
import logging
import math
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

import aiosqlite

from core.audit import audit

SLOW_CALL_SECONDS = 0.5
_STORAGES = {}
_STORAGES_LOCK = threading.Lock()


def _parse_aware(iso: str) -> datetime:
    dt = datetime.fromisoformat(iso)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)  # legacy naive rows were UTC


def env_int(name: str, default: int) -> int:
    """int(env var) that never crashes import: bad/empty value -> default (bad ones are logged)."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        logging.warning("Invalid integer in env %s=%r, using default %s", name, raw, default)
        return default


def resolve_base_dir(base_dir: str | None = None) -> str:
    """Resolve the workspace base directory for bot data."""
    candidate = base_dir or os.getenv("BEANIE_BASE_DIR") or os.getcwd()
    return os.path.abspath(candidate)


def get_storage(base_dir: str | None = None):
    """Get a storage instance scoped to the resolved base directory."""
    resolved = resolve_base_dir(base_dir)
    with _STORAGES_LOCK:
        storage = _STORAGES.get(resolved)
        if storage is None:
            storage = SQLiteStorage(resolved)
            _STORAGES[resolved] = storage
        return storage


def marker_period(last_month, last_year, now_year: int, now_month: int) -> tuple[int, int]:
    """(year, month) of a reset marker. Legacy month-only markers map to the latest occurrence not after now (same month = already reset)."""
    if last_year is None:
        last_year = now_year if last_month <= now_month else now_year - 1
    return last_year, last_month


def _transactional(fn):
    """Run an async storage method inside one transaction (rollback + re-raise on error)."""
    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        async with self._tx():
            return await fn(self, *args, **kwargs)
    return wrapper


class _StrKeyDict(dict):
    """Dict that stores ids as str so lookups work with int or str user ids."""

    def __init__(self, *args, **kwargs):
        super().__init__()
        self.update(*args, **kwargs)

    def update(self, *args, **kwargs):
        for k, v in dict(*args, **kwargs).items():
            self[k] = v

    @classmethod
    def fromkeys(cls, keys, value=None):
        return cls((k, value) for k in keys)

    def copy(self):
        return _StrKeyDict(self)

    def __getitem__(self, key):
        return super().__getitem__(str(key))

    def __contains__(self, key):
        return super().__contains__(str(key))

    def __setitem__(self, key, value):
        super().__setitem__(str(key), value)

    def __delitem__(self, key):
        super().__delitem__(str(key))

    def get(self, key, default=None):
        return super().get(str(key), default)

    def pop(self, key, *args):
        return super().pop(str(key), *args)

    def setdefault(self, key, default=None):
        return super().setdefault(str(key), default)


class SQLiteStorage:
    """Thread-backed SQLite storage using aiosqlite for serialized access."""

    def __init__(self, base_dir: str):
        self.base_dir = resolve_base_dir(base_dir)
        self.data_dir = os.path.join(self.base_dir, "data")
        self.db_path = os.path.join(self.data_dir, "beanie.sqlite3")
        os.makedirs(self.data_dir, exist_ok=True)

        self._closed = False
        self._call_timeout = float(env_int("STORAGE_CALL_TIMEOUT", 30))
        self._lock = asyncio.Lock()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="beanie-sqlite", daemon=True)
        self._started = threading.Event()
        self._thread.start()
        self._started.wait()
        self._call(self._initialize())

    def _run_loop(self):
        asyncio.set_event_loop(self._loop)
        self._started.set()
        self._loop.run_forever()

    def _call(self, coro):
        name = getattr(coro, "__name__", "?")
        start = time.monotonic()
        future = asyncio.run_coroutine_threadsafe(self._serialized(coro), self._loop)
        try:
            result = future.result(timeout=self._call_timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()  # cancels the coroutine: _tx rolls back
            raise TimeoutError(f"storage call {name} timed out after {self._call_timeout:g}s") from None
        elapsed = time.monotonic() - start
        if elapsed > SLOW_CALL_SECONDS:
            logging.warning("storage_slow method=%s secs=%.2f", name, elapsed)
        return result

    async def _serialized(self, coro):
        # One storage op at a time: awaits inside an op must not interleave with another op's commit.
        async with self._lock:
            return await coro

    @contextlib.asynccontextmanager
    async def _tx(self):
        """Commit on success, roll back and re-raise on any error."""
        try:
            yield
            await self._conn.commit()
        except BaseException:
            await self._conn.rollback()
            raise

    def close(self):
        """Close the connection and stop the worker thread. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        with _STORAGES_LOCK:
            for key, value in list(_STORAGES.items()):
                if value is self:
                    del _STORAGES[key]
        self._call(self._conn.close())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)

    @staticmethod
    def _safe_json(raw, default, what: str):
        try:
            return json.loads(raw)
        except (TypeError, ValueError) as e:
            logging.warning("Corrupt JSON in %s, using default: %s", what, e)
            return default

    async def _initialize(self):
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._conn.execute("PRAGMA temp_store=MEMORY")
        await self._conn.execute("PRAGMA cache_size=-8192")
        await self._conn.execute("PRAGMA wal_autocheckpoint=100")
        await self._conn.execute("PRAGMA busy_timeout=5000")
        await self._create_schema()
        await self._run_migrations()
        await self._conn.commit()
        logging.info("SQLite storage ready at %s", self.db_path)

    async def _create_schema(self):
        await self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS guild_config (
                guild_id INTEGER PRIMARY KEY,
                birthday_channel_id INTEGER,
                rank_category_id INTEGER,
                general_channel_id INTEGER,
                auto_shutdown_channel_id INTEGER,
                rank_role_ids_json TEXT NOT NULL,
                features_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS guild_birthday_channels (
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            );

            CREATE TABLE IF NOT EXISTS birthdays (
                guild_id INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                birthday TEXT NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS voice_stats (
                guild_id INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                total_seconds REAL NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS competitors (
                guild_id INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                channel_id INTEGER,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS entry_settings (
                guild_id INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                settings_json TEXT NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS guild_state (
                guild_id INTEGER NOT NULL,
                state_key TEXT NOT NULL,
                value_json TEXT NOT NULL,
                PRIMARY KEY (guild_id, state_key)
            );

            CREATE TABLE IF NOT EXISTS chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                speaker TEXT NOT NULL,
                content TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS voice_stats_archive (
                guild_id INTEGER NOT NULL,
                archive_year INTEGER NOT NULL,
                archive_month INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                total_seconds REAL NOT NULL,
                PRIMARY KEY (guild_id, archive_year, archive_month, user_id)
            );

            CREATE TABLE IF NOT EXISTS tracked_voice_channels (
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                enabled BOOLEAN DEFAULT 1,
                created_at INTEGER,
                PRIMARY KEY (guild_id, channel_id)
            );

            CREATE TABLE IF NOT EXISTS channel_voice_stats (
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                period TEXT NOT NULL,
                total_user_seconds REAL DEFAULT 0,
                PRIMARY KEY (guild_id, channel_id, period)
            );

            CREATE TABLE IF NOT EXISTS channel_voice_stats_archive (
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                archive_year INTEGER NOT NULL,
                archive_month INTEGER NOT NULL,
                total_user_seconds REAL,
                PRIMARY KEY (guild_id, channel_id, archive_year, archive_month)
            );

            CREATE TABLE IF NOT EXISTS economy_accounts (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                coins REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS economy_purchases (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                month TEXT NOT NULL,
                purchase_type TEXT NOT NULL,
                purchase_value REAL NOT NULL,
                PRIMARY KEY (guild_id, user_id, month, purchase_type)
            );

            CREATE TABLE IF NOT EXISTS economy_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'all',
                value REAL NOT NULL,
                starts_at TEXT NOT NULL,
                ends_at TEXT NOT NULL,
                reason TEXT DEFAULT '',
                active INTEGER DEFAULT 1,
                mult REAL NOT NULL DEFAULT 1.0,
                discount REAL NOT NULL DEFAULT 0.0,
                label TEXT NOT NULL DEFAULT ''
            );

            -- Performance Indexes
            CREATE INDEX IF NOT EXISTS idx_voice_stats_guild_user 
                ON voice_stats(guild_id, user_id);
            
            CREATE INDEX IF NOT EXISTS idx_voice_stats_user 
                ON voice_stats(user_id);
            
            CREATE INDEX IF NOT EXISTS idx_birthdays_guild_user 
                ON birthdays(guild_id, user_id);
            
            CREATE INDEX IF NOT EXISTS idx_birthdays_date 
                ON birthdays(birthday);
            
            CREATE INDEX IF NOT EXISTS idx_chat_history_guild_timestamp 
                ON chat_history(guild_id, created_at DESC);
            
            CREATE INDEX IF NOT EXISTS idx_chat_history_speaker 
                ON chat_history(speaker);
            
            CREATE INDEX IF NOT EXISTS idx_competitors_guild_user 
                ON competitors(guild_id, user_id);
            
            CREATE INDEX IF NOT EXISTS idx_voice_stats_archive_guild 
                ON voice_stats_archive(guild_id, archive_year, archive_month);
            
            CREATE INDEX IF NOT EXISTS idx_channel_voice_stats_guild 
                ON channel_voice_stats(guild_id, channel_id);
            
            CREATE INDEX IF NOT EXISTS idx_guild_state_guild 
                ON guild_state(guild_id, state_key);
            """
        )

    def ensure_guild_initialized(self, guild_id: int, guild_dir: str, default_config: dict):
        self._call(self._ensure_guild_initialized(guild_id, guild_dir, default_config))

    async def _ensure_guild_initialized(self, guild_id: int, guild_dir: str, default_config: dict):
        os.makedirs(guild_dir, exist_ok=True)

        config_row = await self._fetchone(
            "SELECT guild_id FROM guild_config WHERE guild_id = ?",
            (guild_id,),
        )
        if config_row is None:
            await self._save_guild_config(guild_id, default_config)
        await self._conn.commit()

    def load_guild_config(self, guild_id: int) -> dict:
        return self._call(self._load_guild_config(guild_id))

    async def _load_guild_config(self, guild_id: int) -> dict:
        row = await self._fetchone(
            "SELECT * FROM guild_config WHERE guild_id = ?",
            (guild_id,),
        )
        if row is None:
            return {}

        channel_rows = await self._fetchall(
            "SELECT channel_id FROM guild_birthday_channels WHERE guild_id = ? ORDER BY position ASC",
            (guild_id,),
        )
        birthday_channel_ids = [channel_row["channel_id"] for channel_row in channel_rows]

        return {
            "birthday_channel_id": row["birthday_channel_id"],
            "birthday_channel_ids": birthday_channel_ids,
            "rank_category_id": row["rank_category_id"],
            "general_channel_id": row["general_channel_id"],
            "patch_notes_channel_id": row["patch_notes_channel_id"],
            "auto_shutdown_channel_id": row["auto_shutdown_channel_id"],
            "rank_role_ids": self._safe_json(row["rank_role_ids_json"], [], f"guild_config.rank_role_ids_json[{guild_id}]"),
            "features": self._safe_json(row["features_json"], {}, f"guild_config.features_json[{guild_id}]"),
        }

    def save_guild_config(self, guild_id: int, config: dict):
        self._call(self._save_guild_config(guild_id, config))

    @_transactional
    async def _save_guild_config(self, guild_id: int, config: dict):
        birthday_channel_ids = list(config.get("birthday_channel_ids") or [])
        primary_birthday_channel_id = birthday_channel_ids[0] if birthday_channel_ids else config.get("birthday_channel_id")

        await self._conn.execute(
            """
            INSERT INTO guild_config (
                guild_id,
                birthday_channel_id,
                rank_category_id,
                general_channel_id,
                patch_notes_channel_id,
                auto_shutdown_channel_id,
                rank_role_ids_json,
                features_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                birthday_channel_id = excluded.birthday_channel_id,
                rank_category_id = excluded.rank_category_id,
                general_channel_id = excluded.general_channel_id,
                patch_notes_channel_id = excluded.patch_notes_channel_id,
                auto_shutdown_channel_id = excluded.auto_shutdown_channel_id,
                rank_role_ids_json = excluded.rank_role_ids_json,
                features_json = excluded.features_json
            """,
            (
                guild_id,
                primary_birthday_channel_id,
                config.get("rank_category_id"),
                config.get("general_channel_id"),
                config.get("patch_notes_channel_id"),
                config.get("auto_shutdown_channel_id"),
                json.dumps(config.get("rank_role_ids", []), ensure_ascii=False),
                json.dumps(config.get("features", {}), ensure_ascii=False),
            ),
        )
        await self._conn.execute(
            "DELETE FROM guild_birthday_channels WHERE guild_id = ?",
            (guild_id,),
        )
        if birthday_channel_ids:
            await self._conn.executemany(
                "INSERT INTO guild_birthday_channels (guild_id, channel_id, position) VALUES (?, ?, ?)",
                [
                    (guild_id, channel_id, position)
                    for position, channel_id in enumerate(birthday_channel_ids)
                ],
            )
        await self._conn.commit()

    def load_birthdays(self, guild_id: int) -> dict:
        return self._call(self._load_birthdays(guild_id))

    async def _load_birthdays(self, guild_id: int) -> dict:
        rows = await self._fetchall(
            "SELECT user_id, birthday FROM birthdays WHERE guild_id = ?",
            (guild_id,),
        )
        return _StrKeyDict((row["user_id"], row["birthday"]) for row in rows)

    def save_birthdays(self, guild_id: int, data: dict):
        self._call(self._save_birthdays(guild_id, data))

    @_transactional
    async def _save_birthdays(self, guild_id: int, data: dict):
        await self._conn.execute("DELETE FROM birthdays WHERE guild_id = ?", (guild_id,))
        if data:
            await self._conn.executemany(
                "INSERT INTO birthdays (guild_id, user_id, birthday) VALUES (?, ?, ?)",
                [(guild_id, str(user_id), value) for user_id, value in data.items()],
            )
        await self._conn.commit()

    def load_voice_stats(self, guild_id: int) -> dict:
        return self._call(self._load_voice_stats(guild_id))

    async def _load_voice_stats(self, guild_id: int) -> dict:
        rows = await self._fetchall(
            "SELECT user_id, total_seconds FROM voice_stats WHERE guild_id = ?",
            (guild_id,),
        )
        return _StrKeyDict((row["user_id"], row["total_seconds"]) for row in rows)

    def save_voice_stats(self, guild_id: int, data: dict):
        self._call(self._save_voice_stats(guild_id, data))

    @_transactional
    async def _save_voice_stats(self, guild_id: int, data: dict):
        await self._conn.execute("DELETE FROM voice_stats WHERE guild_id = ?", (guild_id,))
        if data:
            await self._conn.executemany(
                "INSERT INTO voice_stats (guild_id, user_id, total_seconds) VALUES (?, ?, ?)",
                [
                    (guild_id, str(user_id), self._normalize_voice_total(value))
                    for user_id, value in data.items()
                ],
            )
        await self._conn.commit()

    def load_competitors(self, guild_id: int) -> dict:
        return self._call(self._load_competitors(guild_id))

    async def _load_competitors(self, guild_id: int) -> dict:
        rows = await self._fetchall(
            "SELECT user_id, channel_id FROM competitors WHERE guild_id = ?",
            (guild_id,),
        )
        return _StrKeyDict((row["user_id"], row["channel_id"]) for row in rows)

    def save_competitors(self, guild_id: int, data: dict):
        self._call(self._save_competitors(guild_id, data))

    @_transactional
    async def _save_competitors(self, guild_id: int, data: dict):
        await self._conn.execute("DELETE FROM competitors WHERE guild_id = ?", (guild_id,))
        rows = self._normalize_competitors(guild_id, data)
        if rows:
            await self._conn.executemany(
                "INSERT INTO competitors (guild_id, user_id, channel_id) VALUES (?, ?, ?)",
                rows,
            )
        await self._conn.commit()

    def load_entry_settings(self, guild_id: int) -> dict:
        return self._call(self._load_entry_settings(guild_id))

    async def _load_entry_settings(self, guild_id: int) -> dict:
        rows = await self._fetchall(
            "SELECT user_id, settings_json FROM entry_settings WHERE guild_id = ?",
            (guild_id,),
        )
        return _StrKeyDict(
            (row["user_id"], self._safe_json(row["settings_json"], {}, f"entry_settings[{guild_id}/{row['user_id']}]"))
            for row in rows
        )

    def save_entry_settings(self, guild_id: int, data: dict):
        self._call(self._save_entry_settings(guild_id, data))

    @_transactional
    async def _save_entry_settings(self, guild_id: int, data: dict):
        await self._conn.execute("DELETE FROM entry_settings WHERE guild_id = ?", (guild_id,))
        if data:
            await self._conn.executemany(
                "INSERT INTO entry_settings (guild_id, user_id, settings_json) VALUES (?, ?, ?)",
                [
                    (guild_id, str(user_id), json.dumps(value, ensure_ascii=False))
                    for user_id, value in data.items()
                ],
            )
        await self._conn.commit()

    def load_state(self, guild_id: int) -> dict:
        return self._call(self._load_state(guild_id))

    async def _load_state(self, guild_id: int) -> dict:
        rows = await self._fetchall(
            "SELECT state_key, value_json FROM guild_state WHERE guild_id = ?",
            (guild_id,),
        )
        return {
            row["state_key"]: self._safe_json(row["value_json"], None, f"guild_state[{guild_id}/{row['state_key']}]")
            for row in rows
        }

    def save_state(self, guild_id: int, data: dict):
        self._call(self._save_state(guild_id, data))

    @_transactional
    async def _save_state(self, guild_id: int, data: dict):
        await self._conn.execute("DELETE FROM guild_state WHERE guild_id = ?", (guild_id,))
        if data:
            await self._conn.executemany(
                "INSERT INTO guild_state (guild_id, state_key, value_json) VALUES (?, ?, ?)",
                [
                    (guild_id, str(key), json.dumps(value, ensure_ascii=False))
                    for key, value in data.items()
                ],
            )
        await self._conn.commit()

    def get_guild_state(self, guild_id: int, key: str):
        return self._call(self._get_guild_state(guild_id, key))

    async def _get_guild_state(self, guild_id: int, key: str):
        row = await self._fetchone(
            "SELECT value_json FROM guild_state WHERE guild_id = ? AND state_key = ?",
            (guild_id, key),
        )
        return self._safe_json(row["value_json"], None, f"guild_state[{guild_id}/{key}]") if row else None

    def set_guild_state(self, guild_id: int, key: str, value):
        self._call(self._set_guild_state(guild_id, key, value))

    @_transactional
    async def _set_guild_state(self, guild_id: int, key: str, value):
        await self._conn.execute(
            "INSERT OR REPLACE INTO guild_state (guild_id, state_key, value_json) VALUES (?, ?, ?)",
            (guild_id, key, json.dumps(value, ensure_ascii=False)),
        )

    def append_chat_history(self, guild_id: int, speaker: str, content: str, limit: int):
        self._call(self._append_chat_history(guild_id, speaker, content, limit))

    @_transactional
    async def _append_chat_history(self, guild_id: int, speaker: str, content: str, limit: int):
        await self._conn.execute(
            "INSERT INTO chat_history (guild_id, created_at, speaker, content) VALUES (?, ?, ?, ?)",
            (guild_id, datetime.now(timezone.utc).isoformat(), speaker, content),
        )
        await self._conn.execute(
            """
            DELETE FROM chat_history
            WHERE guild_id = ?
              AND id NOT IN (
                  SELECT id FROM chat_history
                  WHERE guild_id = ?
                  ORDER BY id DESC
                  LIMIT ?
              )
            """,
            (guild_id, guild_id, limit),
        )

    def load_chat_history(self, guild_id: int, limit: int | None = None) -> list[str]:
        return self._call(self._load_chat_history(guild_id, limit))

    async def _load_chat_history(self, guild_id: int, limit: int | None = None) -> list[str]:
        sql = (
            "SELECT created_at, speaker, content FROM chat_history WHERE guild_id = ? ORDER BY id ASC"
            if limit is None
            else "SELECT created_at, speaker, content FROM chat_history WHERE guild_id = ? ORDER BY id DESC LIMIT ?"
        )
        params = (guild_id,) if limit is None else (guild_id, limit)
        rows = await self._fetchall(sql, params)
        if limit is not None:
            rows = list(reversed(rows))
        return [f"[{row['created_at']}] {row['speaker']}: {row['content']}" for row in rows]

    def load_voice_stats_archive(self, guild_id: int, archive_year: int, archive_month: int) -> dict:
        return self._call(self._load_voice_stats_archive(guild_id, archive_year, archive_month))

    async def _load_voice_stats_archive(self, guild_id: int, archive_year: int, archive_month: int) -> dict:
        rows = await self._fetchall(
            "SELECT user_id, total_seconds FROM voice_stats_archive WHERE guild_id = ? AND archive_year = ? AND archive_month = ?",
            (guild_id, archive_year, archive_month),
        )
        return _StrKeyDict((row["user_id"], row["total_seconds"]) for row in rows)

    def archive_voice_stats(self, guild_id: int, archive_year: int, archive_month: int, data: dict):
        self._call(self._archive_voice_stats(guild_id, archive_year, archive_month, data))

    @_transactional
    async def _archive_voice_stats(self, guild_id: int, archive_year: int, archive_month: int, data: dict):
        await self._conn.execute(
            "DELETE FROM voice_stats_archive WHERE guild_id = ? AND archive_year = ? AND archive_month = ?",
            (guild_id, archive_year, archive_month),
        )
        if data:
            await self._conn.executemany(
                """
                INSERT INTO voice_stats_archive
                (guild_id, archive_year, archive_month, user_id, total_seconds)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (guild_id, archive_year, archive_month, str(user_id), self._normalize_voice_total(value))
                    for user_id, value in data.items()
                ],
            )
        await self._conn.commit()

    def load_all_time_voice_stats(self, guild_id: int) -> dict:
        return self._call(self._load_all_time_voice_stats(guild_id))

    async def _load_all_time_voice_stats(self, guild_id: int) -> dict:
        rows = await self._fetchall(
            """
            SELECT user_id, SUM(total_seconds) AS total_seconds
            FROM (
                SELECT user_id, total_seconds FROM voice_stats WHERE guild_id = ?
                UNION ALL
                SELECT user_id, total_seconds FROM voice_stats_archive WHERE guild_id = ?
            )
            GROUP BY user_id
            """,
            (guild_id, guild_id),
        )
        return _StrKeyDict((row["user_id"], row["total_seconds"]) for row in rows)

    def get_lifetime_voice_total(self, guild_id: int, user_id) -> float:
        """Sum of all archived months plus the current live month."""
        return self._call(self._get_lifetime_voice_total(guild_id, user_id))

    async def _get_lifetime_voice_total(self, guild_id: int, user_id) -> float:
        row = await self._fetchone(
            """
            SELECT SUM(total_seconds) AS total FROM (
                SELECT total_seconds FROM voice_stats WHERE guild_id = ? AND user_id = ?
                UNION ALL
                SELECT total_seconds FROM voice_stats_archive WHERE guild_id = ? AND user_id = ?
            )
            """,
            (guild_id, str(user_id), guild_id, str(user_id)),
        )
        return row["total"] or 0.0

    def rollover_month(self, guild_id: int, archive_year: int, archive_month: int, state_updates: dict,
                       clear_purchases: bool = True):
        """Atomically: add live stats to the archive month, zero ALL live stats, save marker keys, clear purchases."""
        users = self._call(self._rollover_month(guild_id, archive_year, archive_month, state_updates, clear_purchases))
        audit("monthly_reset", guild=guild_id, period=f"{archive_year}-{archive_month:02d}", users=users)

    @_transactional
    async def _rollover_month(self, guild_id: int, archive_year: int, archive_month: int, state_updates: dict,
                              clear_purchases: bool):
        # Additive upsert: an existing archive for that month is never overwritten or shrunk.
        cur = await self._conn.execute(
            """
            INSERT INTO voice_stats_archive (guild_id, archive_year, archive_month, user_id, total_seconds)
            SELECT guild_id, ?, ?, user_id, total_seconds FROM voice_stats WHERE guild_id = ? AND total_seconds > 0
            ON CONFLICT(guild_id, archive_year, archive_month, user_id)
            DO UPDATE SET total_seconds = total_seconds + excluded.total_seconds
            """,
            (archive_year, archive_month, guild_id),
        )
        users = cur.rowcount
        await self._conn.execute("UPDATE voice_stats SET total_seconds = 0 WHERE guild_id = ?", (guild_id,))
        for key, value in state_updates.items():
            await self._conn.execute(
                "INSERT OR REPLACE INTO guild_state (guild_id, state_key, value_json) VALUES (?, ?, ?)",
                (guild_id, key, json.dumps(value, ensure_ascii=False)),
            )
        if clear_purchases:
            await self._conn.execute("DELETE FROM economy_purchases WHERE guild_id = ?", (guild_id,))
        return users

    # --- Channel Tracking Methods ---

    def load_tracked_channels(self, guild_id: int) -> list[int]:
        """Load list of tracked channel IDs."""
        return self._call(self._load_tracked_channels(guild_id))

    async def _load_tracked_channels(self, guild_id: int) -> list[int]:
        rows = await self._fetchall(
            "SELECT channel_id FROM tracked_voice_channels WHERE guild_id = ? AND enabled = 1",
            (guild_id,),
        )
        return [row["channel_id"] for row in rows]

    def add_tracked_channel(self, guild_id: int, channel_id: int):
        """Add a channel to tracking."""
        return self._call(self._add_tracked_channel(guild_id, channel_id))

    @_transactional
    async def _add_tracked_channel(self, guild_id: int, channel_id: int):
        await self._conn.execute(
            "INSERT OR REPLACE INTO tracked_voice_channels (guild_id, channel_id, enabled, created_at) VALUES (?, ?, 1, ?)",
            (guild_id, channel_id, int(time.time())),
        )

    def remove_tracked_channel(self, guild_id: int, channel_id: int):
        """Remove a channel from tracking."""
        return self._call(self._remove_tracked_channel(guild_id, channel_id))

    @_transactional
    async def _remove_tracked_channel(self, guild_id: int, channel_id: int):
        await self._conn.execute(
            "DELETE FROM tracked_voice_channels WHERE guild_id = ? AND channel_id = ?",
            (guild_id, channel_id),
        )

    def load_channel_voice_stats(self, guild_id: int, channel_id: int, period: str) -> float:
        """Load total seconds for a channel in a period."""
        return self._call(self._load_channel_voice_stats(guild_id, channel_id, period))

    async def _load_channel_voice_stats(self, guild_id: int, channel_id: int, period: str) -> float:
        row = await self._fetchone(
            "SELECT total_user_seconds FROM channel_voice_stats WHERE guild_id = ? AND channel_id = ? AND period = ?",
            (guild_id, channel_id, period),
        )
        return row["total_user_seconds"] if row else 0.0

    def save_channel_voice_stats(self, guild_id: int, channel_id: int, period: str, total_seconds: float):
        """Save channel stats for a period."""
        return self._call(self._save_channel_voice_stats(guild_id, channel_id, period, total_seconds))

    @_transactional
    async def _save_channel_voice_stats(self, guild_id: int, channel_id: int, period: str, total_seconds: float):
        await self._conn.execute(
            "INSERT OR REPLACE INTO channel_voice_stats (guild_id, channel_id, period, total_user_seconds) VALUES (?, ?, ?, ?)",
            (guild_id, channel_id, period, total_seconds),
        )

    def add_to_channel_stats(self, guild_id: int, channel_id: int, period: str, seconds: float):
        """Add seconds to channel stats."""
        return self._call(self._add_to_channel_stats(guild_id, channel_id, period, seconds))

    @_transactional
    async def _add_to_channel_stats(self, guild_id: int, channel_id: int, period: str, seconds: float):
        await self._conn.execute(
            """INSERT INTO channel_voice_stats (guild_id, channel_id, period, total_user_seconds) VALUES (?, ?, ?, ?)
               ON CONFLICT(guild_id, channel_id, period)
               DO UPDATE SET total_user_seconds = total_user_seconds + excluded.total_user_seconds""",
            (guild_id, channel_id, period, seconds),
        )

    def reset_channel_stats_for_period(self, guild_id: int, period: str):
        """Reset all channel stats for a period to 0."""
        return self._call(self._reset_channel_stats_for_period(guild_id, period))

    @_transactional
    async def _reset_channel_stats_for_period(self, guild_id: int, period: str):
        await self._conn.execute(
            "DELETE FROM channel_voice_stats WHERE guild_id = ? AND period = ?",
            (guild_id, period),
        )

    def archive_channel_stats(self, guild_id: int, archive_year: int, archive_month: int, channel_id: int, total_seconds: float):
        """Archive channel stats for a month."""
        return self._call(self._archive_channel_stats(guild_id, archive_year, archive_month, channel_id, total_seconds))

    @_transactional
    async def _archive_channel_stats(self, guild_id: int, archive_year: int, archive_month: int, channel_id: int, total_seconds: float):
        await self._conn.execute(
            """
            INSERT OR REPLACE INTO channel_voice_stats_archive
            (guild_id, channel_id, archive_year, archive_month, total_user_seconds)
            VALUES (?, ?, ?, ?, ?)
            """,
            (guild_id, channel_id, archive_year, archive_month, total_seconds),
        )

    def load_all_time_channel_stats(self, guild_id: int, channel_id: int) -> float:
        """Load all-time total seconds for a channel."""
        return self._call(self._load_all_time_channel_stats(guild_id, channel_id))

    async def _load_all_time_channel_stats(self, guild_id: int, channel_id: int) -> float:
        row = await self._fetchone(
            """
            SELECT SUM(total_user_seconds) AS total_seconds
            FROM (
                SELECT total_user_seconds FROM channel_voice_stats WHERE guild_id = ? AND channel_id = ?
                UNION ALL
                SELECT total_user_seconds FROM channel_voice_stats_archive WHERE guild_id = ? AND channel_id = ?
            )
            """,
            (guild_id, channel_id, guild_id, channel_id),
        )
        return row["total_seconds"] if row and row["total_seconds"] else 0.0

    # --- Economy Methods ---

    def get_balance(self, guild_id: int, user_id: int) -> float:
        return self._call(self._get_balance(guild_id, user_id))

    async def _get_balance(self, guild_id: int, user_id: int) -> float:
        row = await self._fetchone(
            "SELECT coins FROM economy_accounts WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        return row["coins"] if row else 0.0

    def add_coins(self, guild_id: int, user_id: int, amount: float) -> float:
        return self._call(self._add_coins(guild_id, user_id, amount))

    @_transactional
    async def _add_coins(self, guild_id: int, user_id: int, amount: float) -> float:
        await self._conn.execute(
            """INSERT INTO economy_accounts (guild_id, user_id, coins) VALUES (?, ?, ?)
               ON CONFLICT(guild_id, user_id) DO UPDATE SET coins = coins + ?""",
            (guild_id, user_id, amount, amount),
        )
        row = await self._fetchone(
            "SELECT coins FROM economy_accounts WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        return row["coins"] if row else amount

    def spend_coins(self, guild_id: int, user_id: int, amount: float) -> bool:
        return self._call(self._spend_coins(guild_id, user_id, amount))

    async def _spend_coins(self, guild_id: int, user_id: int, amount: float) -> bool:
        async with self._tx():
            return await self._debit(guild_id, user_id, amount)

    async def _debit(self, guild_id: int, user_id: int, amount: float) -> bool:
        """Conditional debit (no commit): one UPDATE, so the balance can never go negative."""
        if not (math.isfinite(amount) and amount >= 0):  # rejects nan/inf/negative
            return False
        if amount == 0:
            return True
        cursor = await self._conn.execute(
            "UPDATE economy_accounts SET coins = coins - ? WHERE guild_id = ? AND user_id = ? AND coins >= ?",
            (amount, guild_id, user_id, amount),
        )
        return cursor.rowcount == 1

    def spend_and_add_purchase(self, guild_id: int, user_id: int, amount: float,
                               month: str, ptype: str, value: float, voice_seconds: float = 0.0) -> bool:
        """Spend coins, record the purchase and credit voice seconds in ONE transaction. False if balance too low."""
        return self._call(self._spend_and_add_purchase(guild_id, user_id, amount, month, ptype, value, voice_seconds))

    @_transactional
    async def _spend_and_add_purchase(self, guild_id: int, user_id: int, amount: float,
                                      month: str, ptype: str, value: float, voice_seconds: float = 0.0) -> bool:
        if not await self._debit(guild_id, user_id, amount):
            return False
        await self._insert_purchase(guild_id, user_id, month, ptype, value)
        if voice_seconds:
            await self._add_voice_seconds(guild_id, user_id, voice_seconds)
        return True

    async def _add_voice_seconds(self, guild_id: int, user_id: int, seconds: float):
        await self._conn.execute(
            """INSERT INTO voice_stats (guild_id, user_id, total_seconds) VALUES (?, ?, ?)
               ON CONFLICT(guild_id, user_id) DO UPDATE SET total_seconds = total_seconds + ?""",
            (guild_id, str(user_id), seconds, seconds),
        )

    def transfer_coins(self, guild_id: int, from_user_id: int, to_user_id: int,
                       debit: float, credit: float) -> bool:
        """Debit sender and credit recipient in ONE transaction (debit may exceed credit, e.g. tax)."""
        return self._call(self._transfer_coins(guild_id, from_user_id, to_user_id, debit, credit))

    @_transactional
    async def _transfer_coins(self, guild_id: int, from_user_id: int, to_user_id: int,
                              debit: float, credit: float) -> bool:
        if from_user_id == to_user_id or not (math.isfinite(credit) and credit >= 0):
            return False
        if not await self._debit(guild_id, from_user_id, debit):
            return False
        await self._conn.execute(
            """INSERT INTO economy_accounts (guild_id, user_id, coins) VALUES (?, ?, ?)
               ON CONFLICT(guild_id, user_id) DO UPDATE SET coins = coins + ?""",
            (guild_id, to_user_id, credit, credit),
        )
        return True

    def add_purchase(self, guild_id: int, user_id: int, month: str, ptype: str, value: float):
        self._call(self._add_purchase(guild_id, user_id, month, ptype, value))

    @_transactional
    async def _add_purchase(self, guild_id: int, user_id: int, month: str, ptype: str, value: float):
        await self._insert_purchase(guild_id, user_id, month, ptype, value)

    async def _insert_purchase(self, guild_id: int, user_id: int, month: str, ptype: str, value: float):
        await self._conn.execute(
            """INSERT INTO economy_purchases (guild_id, user_id, month, purchase_type, purchase_value)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(guild_id, user_id, month, purchase_type)
               DO UPDATE SET purchase_value = purchase_value + ?""",
            (guild_id, user_id, month, ptype, value, value),
        )

    def get_purchase(self, guild_id: int, user_id: int, month: str, ptype: str) -> float:
        return self._call(self._get_purchase(guild_id, user_id, month, ptype))

    async def _get_purchase(self, guild_id: int, user_id: int, month: str, ptype: str) -> float:
        row = await self._fetchone(
            "SELECT purchase_value FROM economy_purchases WHERE guild_id = ? AND user_id = ? AND month = ? AND purchase_type = ?",
            (guild_id, user_id, month, ptype),
        )
        return row["purchase_value"] if row else 0.0

    def get_all_purchases(self, guild_id: int, user_id: int, month: str) -> dict:
        return self._call(self._get_all_purchases(guild_id, user_id, month))

    async def _get_all_purchases(self, guild_id: int, user_id: int, month: str) -> dict:
        rows = await self._fetchall(
            "SELECT purchase_type, purchase_value FROM economy_purchases WHERE guild_id = ? AND user_id = ? AND month = ?",
            (guild_id, user_id, month),
        )
        return {row["purchase_type"]: row["purchase_value"] for row in rows}

    def clear_purchases(self, guild_id: int):
        self._call(self._clear_purchases(guild_id))

    @_transactional
    async def _clear_purchases(self, guild_id: int):
        await self._conn.execute(
            "DELETE FROM economy_purchases WHERE guild_id = ?",
            (guild_id,),
        )

    def get_coin_leaderboard(self, guild_id: int, limit: int = 10) -> list:
        return self._call(self._get_coin_leaderboard(guild_id, limit))

    async def _get_coin_leaderboard(self, guild_id: int, limit: int = 10) -> list:
        rows = await self._fetchall(
            "SELECT user_id, coins FROM economy_accounts WHERE guild_id = ? ORDER BY coins DESC LIMIT ?",
            (guild_id, limit),
        )
        return [(int(row["user_id"]), round(row["coins"], 1)) for row in rows]

    async def _run_migrations(self):
        """Apply schema migrations for tables that may already exist."""
        try:
            await self._conn.execute("ALTER TABLE guild_config ADD COLUMN patch_notes_channel_id INTEGER")
        except sqlite3.OperationalError as e:
            if "duplicate column name" not in str(e):
                logging.error("Migration failed: %s", e)
                raise
        for col, ddl in (("mult", "REAL NOT NULL DEFAULT 1.0"), ("discount", "REAL NOT NULL DEFAULT 0.0"),
                         ("label", "TEXT NOT NULL DEFAULT ''")):
            try:
                await self._conn.execute(f"ALTER TABLE economy_events ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError as e:
                if "duplicate column name" not in str(e):
                    logging.error("Migration failed: %s", e)
                    raise

    # ── Event CRUD ──────────────────────────────────────────────────────

    def add_event(self, guild_id: int, event_type: str, scope: str, value: float,
                  starts_at: str, ends_at: str, reason: str = "",
                  mult: float = 1.0, discount: float = 0.0, label: str = "") -> int:
        return self._call(self._add_event(guild_id, event_type, scope, value, starts_at, ends_at,
                                          reason, mult, discount, label))

    @_transactional
    async def _add_event(self, guild_id: int, event_type: str, scope: str, value: float,
                         starts_at: str, ends_at: str, reason: str = "",
                         mult: float = 1.0, discount: float = 0.0, label: str = "") -> int:
        cursor = await self._conn.execute(
            """INSERT INTO economy_events (guild_id, event_type, scope, value, starts_at, ends_at, reason,
                                           mult, discount, label)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (guild_id, event_type, scope, value, starts_at, ends_at, reason, mult, discount, label),
        )
        return cursor.lastrowid

    def get_active_custom_events(self, guild_id: int, now_iso: str) -> list:
        return self._call(self._get_active_custom_events(guild_id, now_iso))

    async def _get_active_custom_events(self, guild_id: int, now_iso: str) -> list:
        rows = await self._fetchall(
            """SELECT id, guild_id, event_type, scope, value, starts_at, ends_at, reason, mult, discount, label
               FROM economy_events
               WHERE guild_id IN (0, ?) AND active = 1""",
            (guild_id,),
        )
        # Compare as datetimes: ISO strings with different offsets do not sort chronologically.
        now = _parse_aware(now_iso)
        active = []
        for r in rows:
            try:
                if _parse_aware(r["starts_at"]) <= now <= _parse_aware(r["ends_at"]):
                    active.append(dict(r))
            except (ValueError, TypeError):
                logging.warning("Skipping economy event %s with unparsable times", r["id"])
        return active

    def deactivate_event(self, event_id: int):
        self._call(self._deactivate_event(event_id))

    @_transactional
    async def _deactivate_event(self, event_id: int):
        await self._conn.execute(
            "UPDATE economy_events SET active = 0 WHERE id = ?",
            (event_id,),
        )

    def deactivate_guild_events(self, guild_id: int):
        self._call(self._deactivate_guild_events(guild_id))

    @_transactional
    async def _deactivate_guild_events(self, guild_id: int):
        await self._conn.execute(
            "UPDATE economy_events SET active = 0 WHERE guild_id = ? AND active = 1",
            (guild_id,),
        )

    def get_all_events_for_guild(self, guild_id: int) -> list:
        return self._call(self._get_all_events_for_guild(guild_id))

    async def _get_all_events_for_guild(self, guild_id: int) -> list:
        rows = await self._fetchall(
            """SELECT id, guild_id, event_type, scope, value, starts_at, ends_at, reason, active
               FROM economy_events
               WHERE guild_id IN (0, ?)
               ORDER BY starts_at DESC, id DESC""",  # id tiebreak: Windows clock ties made "newest first" random
            (guild_id,),
        )
        return [dict(row) for row in rows]

    async def _fetchone(self, sql: str, params=()):
        async with self._conn.execute(sql, params) as cursor:
            return await cursor.fetchone()

    async def _fetchall(self, sql: str, params=()):
        async with self._conn.execute(sql, params) as cursor:
            return await cursor.fetchall()


    @staticmethod
    def _normalize_voice_total(value) -> float:
        if isinstance(value, dict):
            value = value.get("total", 0)
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                pass
        if isinstance(value, (int, float)):
            total = float(value)  # huge ints raise OverflowError on purpose: callers roll back
            if math.isfinite(total) and total >= 0:
                return total
        logging.warning("Invalid voice total %r replaced with 0.0", value)
        return 0.0

    @staticmethod
    def _normalize_competitors(guild_id: int, data) -> list[tuple[int, str, int | None]]:
        if isinstance(data, list):
            return [(guild_id, str(user_id), None) for user_id in data]
        if isinstance(data, dict):
            return [(guild_id, str(user_id), channel_id) for user_id, channel_id in data.items()]
        return []