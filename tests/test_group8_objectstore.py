"""Group 8: object store (Garage/S3), SFX bucket integration, SQLite backup/restore. No network."""
import asyncio
import gzip
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import features.voice_track as vt
from core import backup as bk
from core.guild_config import GuildConfig
from core.object_store import ObjectStore, backup_key, sfx_key
from core.storage import SQLiteStorage

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import restore_db  # noqa: E402
import sync_sfx  # noqa: E402

GID, UID = 1000, 42


class FakeObjectStore:
    def __init__(self, configured=True, fail_put=False):
        self.configured, self.fail_put = configured, fail_put
        self.objs = {}

    async def put_file(self, key, path, content_type=None):
        if self.fail_put:
            return False
        with open(path, "rb") as f:
            self.objs[key] = f.read()
        return True

    async def get_file(self, key, dest, timeout=None):
        if key not in self.objs:
            return False
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(self.objs[key])
        return True

    async def stat(self, key):
        return len(self.objs[key]) if key in self.objs else None

    async def exists(self, key):
        return key in self.objs

    async def delete(self, key):
        self.objs.pop(key, None)
        return True

    async def list(self, prefix):
        return sorted(k for k in self.objs if k.startswith(prefix))

    async def ensure_bucket(self):
        return True


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setenv("BEANIE_BASE_DIR", str(tmp_path))
    return tmp_path


def _stage(ext=".mp3", data=b"ID3audio"):
    st = vt._stage_path(GID, UID, ext)
    with open(st, "wb") as f:
        f.write(data)
    return st


def _install(ext, data=b"ID3audio"):
    vt._install_custom(_stage(ext, data), GID, UID, ext)


def test_upload_after_install_and_stale_deleted(base):
    store = FakeObjectStore()
    store.objs[sfx_key(GID, UID, ".ogg")] = b"old"
    with patch.object(vt, "get_object_store", return_value=store):
        _install(".mp3")
        asyncio.run(vt._sync_custom_to_store(GID, UID, ".mp3"))
    assert store.objs[sfx_key(GID, UID, ".mp3")] == b"ID3audio"
    assert sfx_key(GID, UID, ".ogg") not in store.objs


def test_upload_failure_keeps_local_and_does_not_raise(base):
    store = FakeObjectStore(fail_put=True)
    with patch.object(vt, "get_object_store", return_value=store):
        _install(".mp3")
        asyncio.run(vt._sync_custom_to_store(GID, UID, ".mp3"))
    assert os.path.exists(GuildConfig.get_user_sfx_path(GID, UID, ".mp3"))


def test_disabled_store_is_noop(base):
    store = FakeObjectStore(configured=False)
    with patch.object(vt, "get_object_store", return_value=store):
        _install(".mp3")
        asyncio.run(vt._sync_custom_to_store(GID, UID, ".mp3"))
    assert store.objs == {}


def test_playback_downloads_on_cache_miss(base):
    store = FakeObjectStore()
    store.objs[sfx_key(GID, UID, ".mp3")] = b"ID3remote"
    feat = vt.VoiceTrackingFeature.__new__(vt.VoiceTrackingFeature)
    feat.audio_lock = asyncio.Lock()
    feat.ffmpeg_exec = "ffmpeg"
    feat.bot = MagicMock(voice_clients=[])
    feat._reset_entry_setting = MagicMock()
    member = SimpleNamespace(id=UID, display_name="x", guild=SimpleNamespace(id=GID))

    async def go():
        with patch.object(vt, "get_object_store", return_value=store), \
                patch.object(vt.discord, "FFmpegPCMAudio", side_effect=RuntimeError("stop")) as ff:
            try:
                await feat.play_entrance_sound(member, MagicMock(id=1), "Immortal", {"type": "file"})
            except RuntimeError:
                pass
            return ff.call_args_list[0]  # first call = the custom file (TTS fallback source is now built before connect)

    call = asyncio.run(go())
    cf = GuildConfig.get_user_sfx_path(GID, UID, ".mp3")
    assert call is not None and call.args[0] == cf  # reached playback with the downloaded cache file


def test_backup_key_and_prune_and_catchup():
    now = datetime(2026, 1, 5, 4, 0, 0)
    assert backup_key(now) == "backups/beanie-20260105-040000.sqlite3.gz"
    keys = [backup_key(now - timedelta(days=i)) for i in range(5)] + ["backups/junk"]
    assert bk.sorted_backups(keys)[-1] == backup_key(now)
    assert not bk.needs_backup(keys, now + timedelta(hours=23))
    assert bk.needs_backup(keys, now + timedelta(hours=25))
    assert bk.needs_backup([], now)


def test_backup_task_time_is_vietnam():
    from features.backup import backup_time
    t = backup_time(4)
    assert t.hour == 4 and t.utcoffset() == timedelta(hours=7)


def _seed(storage):
    storage.save_voice_stats(GID, {"1": 100})


def test_make_backup_consistent_and_prunes(tmp_path):
    st = SQLiteStorage(str(tmp_path))
    try:
        _seed(st)
        store = FakeObjectStore()
        t0 = datetime(2026, 1, 1, 4, 0, 0)
        keys = [asyncio.run(bk.make_backup(st, store, t0 + timedelta(days=i), keep=3)) for i in range(5)]
        assert all(keys)
        assert asyncio.run(store.list("backups/")) == sorted(keys)[-3:]
        out = tmp_path / "snap.sqlite3"
        with open(out, "wb") as f:
            f.write(gzip.decompress(store.objs[keys[-1]]))
        assert bk.integrity_ok(str(out))
        con = sqlite3.connect(out)
        assert con.execute("select count(*) from sqlite_master").fetchone()[0] > 0
        con.close()
        assert not os.listdir(os.path.join(st.data_dir, "backup_tmp"))  # temp files removed
    finally:
        st.close()


def test_make_backup_upload_failure_returns_none_and_never_prunes(tmp_path):
    st = SQLiteStorage(str(tmp_path))
    try:
        store = FakeObjectStore(fail_put=True)
        store.objs[backup_key(datetime(2020, 1, 1))] = b"x"
        assert asyncio.run(bk.make_backup(st, store, datetime(2026, 1, 1), keep=1)) is None
        assert len(store.objs) == 1
    finally:
        st.close()


def test_restore_refuses_overwrite_then_verifies(tmp_path):
    st = SQLiteStorage(str(tmp_path / "a"))
    try:
        _seed(st)
        store = FakeObjectStore()
        key = asyncio.run(bk.make_backup(st, store, datetime(2026, 1, 1, 4)))
    finally:
        st.close()
    dest = tmp_path / "restored.sqlite3"
    dest.write_bytes(b"existing")
    assert asyncio.run(restore_db.main([ "latest", "--dest", str(dest)], store)) == 1
    assert dest.read_bytes() == b"existing"
    assert asyncio.run(restore_db.main([key, "--dest", str(dest), "--force"], store)) == 0
    assert bk.integrity_ok(str(dest))
    # corrupt backup is rejected and leaves dest untouched
    store.objs[key] = gzip.compress(b"not a database" * 100)
    before = dest.read_bytes()
    assert asyncio.run(restore_db.main([key, "--dest", str(dest), "--force"], store)) == 1
    assert dest.read_bytes() == before
    assert not [p for p in os.listdir(tmp_path) if p.endswith((".gz", ".restore"))]


def test_sync_sfx_push_idempotent_and_pull(base):
    _install(".mp3", b"ID3one")
    store = FakeObjectStore()
    root = os.path.join(str(base), GuildConfig.SFX_DIR)
    assert asyncio.run(sync_sfx.push(store, root)) == (1, 0, 0)
    assert asyncio.run(sync_sfx.push(store, root)) == (0, 1, 0)
    os.remove(GuildConfig.get_user_sfx_path(GID, UID, ".mp3"))
    assert asyncio.run(sync_sfx.pull(store, root)) == (1, 0, 0)
    assert asyncio.run(sync_sfx.pull(store, root)) == (0, 1, 0)


# --- real ObjectStore with a fake SDK client ---

class FakeSDK:
    def __init__(self):
        self.calls, self.threads = [], []

    def _rec(self, name):
        import threading
        self.calls.append(name)
        self.threads.append(threading.current_thread() is threading.main_thread())

    def fput_object(self, bucket, key, path, content_type=None):
        self._rec("fput")

    def stat_object(self, bucket, key):
        self._rec("stat")
        e = Exception("nf")
        e.code = "NoSuchKey"
        raise e

    def fget_object(self, bucket, key, path):
        self._rec("fget")
        e = Exception("nf")
        e.code = "NoSuchKey"
        raise e

    def remove_object(self, bucket, key):
        self._rec("rm")


def test_object_store_uses_threads_and_handles_missing(tmp_path):
    sdk = FakeSDK()
    store = ObjectStore("http://garage:3900", "b", "k", "s", client=sdk)
    f = tmp_path / "f"
    f.write_bytes(b"x")

    async def go():
        assert await store.put_file("k1", str(f)) is True
        assert await store.exists("k1") is False
        assert await store.get_file("k1", str(tmp_path / "d" / "o")) is False
        assert await store.delete("k1") is True

    asyncio.run(go())
    assert sdk.calls == ["fput", "stat", "fget", "rm"]
    assert not any(sdk.threads)  # all SDK calls ran off the main thread


def test_object_store_timeout_and_error_return_false(tmp_path):
    class Slow(FakeSDK):
        def fput_object(self, *a, **k):
            time.sleep(0.5)

        def remove_object(self, *a, **k):
            raise ConnectionError("down")

    store = ObjectStore("http://garage:3900", "b", "k", "s", timeout=0.05, client=Slow())
    f = tmp_path / "f"
    f.write_bytes(b"x")
    with patch("core.object_store.audit") as aud:
        assert asyncio.run(store.put_file("k", str(f))) is False
        assert asyncio.run(store.delete("k")) is False
    assert aud.call_count == 2 and aud.call_args.args[0] == "s3_error"


def test_object_store_disabled_when_unconfigured():
    s = ObjectStore("", "b", "", "")
    assert not s.configured
    assert asyncio.run(s.put_file("k", "p")) is False
    assert asyncio.run(s.list("x")) == []
    assert ObjectStore("https://h:3900", "b", "k", "s")._secure is True
