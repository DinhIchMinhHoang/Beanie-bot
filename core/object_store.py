"""Thin async wrapper over the `minio` SDK (works with Garage). Disabled when S3_ENDPOINT is empty.

Every SDK call runs via asyncio.to_thread under asyncio.wait_for(S3_TIMEOUT). Transient errors never
propagate: methods return False/None/[] and log a warning + audit('s3_error').
"""

import asyncio
import logging
import os
import uuid
from urllib.parse import urlparse

from core.audit import audit


def sfx_key(guild_id, user_id, ext) -> str:
    return f"sfx/{int(guild_id)}/custom_{int(user_id)}{ext}"


def backup_key(now) -> str:
    return f"backups/beanie-{now.strftime('%Y%m%d-%H%M%S')}.sqlite3.gz"


class ObjectStore:
    def __init__(self, endpoint="", bucket="beanie", access_key="", secret_key="",
                 region="garage", secure=None, timeout=10, client=None):
        self.bucket = bucket
        self.timeout = float(timeout)
        self._client = client
        self._endpoint, self._access, self._secret = endpoint or "", access_key, secret_key
        self._region = region
        host = urlparse(self._endpoint if "://" in self._endpoint else f"//{self._endpoint}")
        self._host = host.netloc
        self._secure = secure if secure is not None else self._endpoint.lower().startswith("https://")
        self.configured = bool(client or (self._host and access_key and secret_key))

    def _sdk(self):
        if self._client is None:
            import urllib3
            from minio import Minio
            http = urllib3.PoolManager(
                timeout=urllib3.Timeout(connect=3, read=self.timeout),
                retries=urllib3.Retry(total=1, backoff_factor=0.2),
            )
            self._client = Minio(self._host, access_key=self._access, secret_key=self._secret,
                                 secure=self._secure, region=self._region, http_client=http)
        return self._client

    async def _run(self, op, key, fn, default, timeout=None):
        if not self.configured:
            return default
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn), timeout or self.timeout)
        except Exception as e:  # incl. TimeoutError; the worker thread may finish in background
            logging.warning("s3 %s %s failed: %s: %s", op, key, type(e).__name__, e)
            audit("s3_error", op=op, key=key, err=type(e).__name__)
            return default

    @staticmethod
    def _missing(e) -> bool:
        return getattr(e, "code", "") in ("NoSuchKey", "NoSuchObject", "NoSuchBucket")

    async def put_file(self, key, path, content_type=None) -> bool:
        def fn():
            self._sdk().fput_object(self.bucket, key, path, content_type=content_type or "application/octet-stream")
            return True
        return await self._run("put", key, fn, False)

    async def get_file(self, key, dest_path, timeout=None) -> bool:
        """Download to a temp file then os.replace. False if missing or on error."""
        def fn():
            os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
            tmp = f"{dest_path}.{uuid.uuid4().hex}.part"
            try:
                self._sdk().fget_object(self.bucket, key, tmp)
                os.replace(tmp, dest_path)
                return True
            except Exception as e:
                if self._missing(e):
                    return False
                raise
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        return await self._run("get", key, fn, False, timeout)

    async def stat(self, key):
        """Object size in bytes, or None when missing/error."""
        def fn():
            try:
                return self._sdk().stat_object(self.bucket, key).size
            except Exception as e:
                if self._missing(e):
                    return None
                raise
        return await self._run("stat", key, fn, None)

    async def exists(self, key) -> bool:
        return await self.stat(key) is not None

    async def delete(self, key) -> bool:
        def fn():
            self._sdk().remove_object(self.bucket, key)
            return True
        return await self._run("delete", key, fn, False)

    async def list(self, prefix) -> list:
        def fn():
            return [o.object_name for o in self._sdk().list_objects(self.bucket, prefix=prefix, recursive=True)]
        return await self._run("list", prefix, fn, [])

    async def ensure_bucket(self) -> bool:
        def fn():
            c = self._sdk()
            if not c.bucket_exists(self.bucket):
                c.make_bucket(self.bucket)
            return True
        return await self._run("ensure_bucket", self.bucket, fn, False)


_STORE = None


def get_object_store() -> ObjectStore:
    """Singleton built from BotConfig (disabled instance when S3 is not configured)."""
    global _STORE
    if _STORE is None:
        from core.config import BotConfig as c
        _STORE = ObjectStore(c.S3_ENDPOINT, c.S3_BUCKET, c.S3_ACCESS_KEY, c.S3_SECRET_KEY,
                             c.S3_REGION, c.S3_SECURE, c.S3_TIMEOUT)
    return _STORE
