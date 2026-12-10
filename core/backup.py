"""SQLite backups to the object store: consistent snapshot (VACUUM INTO), gzip, upload, prune; restore + verify."""

import asyncio
import gzip
import logging
import os
import re
import shutil
import sqlite3
import uuid
from datetime import datetime, timedelta

import pytz

from core.audit import audit
from core.object_store import backup_key

VN = pytz.timezone("Asia/Ho_Chi_Minh")
PREFIX = "backups/"
_KEY_RE = re.compile(r"beanie-(\d{8}-\d{6})\.sqlite3\.gz$")


def key_time(key):
    """Naive timestamp encoded in a backup key, or None."""
    m = _KEY_RE.search(key)
    return datetime.strptime(m.group(1), "%Y%m%d-%H%M%S") if m else None


def sorted_backups(keys):
    """Valid backup keys, oldest first."""
    return sorted((k for k in keys if key_time(k)), key=key_time)


def needs_backup(keys, now, max_age_hours=24) -> bool:
    """True when there is no backup or the newest is older than max_age_hours (VN wall time)."""
    ks = sorted_backups(keys)
    if not ks:
        return True
    return now.replace(tzinfo=None) - key_time(ks[-1]) > timedelta(hours=max_age_hours)


def _gzip_file(src, dst):
    with open(src, "rb") as fi, gzip.open(dst, "wb", compresslevel=6) as fo:
        shutil.copyfileobj(fi, fo, 1024 * 1024)


async def make_backup(storage, store, now=None, keep=14):
    """Backup and prune. Returns the uploaded key, or None on any failure (never raises)."""
    now = now or datetime.now(VN)
    key = backup_key(now)
    tmp_dir = os.path.join(storage.data_dir, "backup_tmp")
    base = os.path.join(tmp_dir, uuid.uuid4().hex)
    snap, gz = base + ".sqlite3", base + ".sqlite3.gz"
    size, ok = 0, False
    try:
        os.makedirs(tmp_dir, exist_ok=True)

        async def vacuum():  # runs on the storage thread/connection, serialized with other ops
            await storage._conn.execute("VACUUM INTO ?", (snap,))

        await asyncio.to_thread(storage._call, vacuum())
        await asyncio.to_thread(_gzip_file, snap, gz)
        size = os.path.getsize(gz)
        ok = await store.put_file(key, gz, "application/gzip")
        if ok:
            keys = sorted_backups(await store.list(PREFIX))
            for old in keys[:-max(int(keep), 1)]:
                await store.delete(old)
    except Exception as e:
        logging.error("backup failed: %s: %s", type(e).__name__, e)
    finally:
        for p in (snap, gz):
            try:
                os.remove(p)
            except OSError:
                pass
    audit("backup", key=key, size=size, ok=ok)
    return key if ok else None


def integrity_ok(path) -> bool:
    con = sqlite3.connect(path)
    try:
        return con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    except sqlite3.DatabaseError:  # e.g. "file is not a database"
        return False
    finally:
        con.close()


async def restore(store, key, dest, force=False):
    """Download backup (key or 'latest'), gunzip, integrity_check, then move to dest.

    Raises FileExistsError (dest exists, no force), FileNotFoundError (no backup), ValueError (corrupt).
    """
    if os.path.exists(dest) and not force:
        raise FileExistsError(f"{dest} exists; use --force to overwrite")
    if key == "latest":
        ks = sorted_backups(await store.list(PREFIX))
        if not ks:
            raise FileNotFoundError("no backups in bucket")
        key = ks[-1]
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    gz, tmp = f"{dest}.{uuid.uuid4().hex}.gz", f"{dest}.{uuid.uuid4().hex}.restore"
    try:
        if not await store.get_file(key, gz):
            raise FileNotFoundError(f"cannot download {key}")

        def unpack():
            with gzip.open(gz, "rb") as fi, open(tmp, "wb") as fo:
                shutil.copyfileobj(fi, fo, 1024 * 1024)
            return integrity_ok(tmp)

        if not await asyncio.to_thread(unpack):
            raise ValueError(f"integrity_check failed for {key}")
        for ext in ("-wal", "-shm"):  # stale WAL of the replaced DB must not be applied to the restored file
            if force and os.path.exists(dest + ext):
                os.remove(dest + ext)
        os.replace(tmp, dest)
    finally:
        for p in (gz, tmp):
            try:
                os.remove(p)
            except OSError:
                pass
    return key
