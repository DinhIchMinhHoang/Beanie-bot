"""Synthetic resource load test, NO Discord connection. Uses real project code on a temp SQLite DB.

Usage (inside the bot image): python scripts/loadtest.py [--guilds 10] [--users 300] [--chats 200]
Prints peak RSS (VmHWM), ffmpeg child peak RSS, p95 event-loop lag (50 ms ticker), CPU seconds. Exit 0 = ran.
Linux only (/proc). Fake LLM, ffmpeg decodes a generated sine wave (stands in for gTTS mp3 playback).
--voice N runs N concurrent ffmpeg decodes (N simultaneous voice sessions). Backup goes to the S3 store
from env (S3_ENDPOINT etc., Garage); without S3 a local sink is used.
--idle SECONDS: import all cogs (like main.py --check), then idle with a heartbeat-like loop.
"""
import argparse
import asyncio
import gzip
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp(prefix="beanie-load-", dir=os.environ.get("LOADTEST_DIR"))
os.environ["BEANIE_BASE_DIR"] = TMP  # before core.config import: storage lives in TMP
os.environ.setdefault("DISCORD_TOKEN", "dummy")

from core.config import BotConfig  # noqa: E402
from features.ai_chat import AIChatFeature  # noqa: E402
from core.backup import make_backup  # noqa: E402
import main as botmain  # noqa: E402  (builds the bot object only; never logs in)
for _m in botmain.FEATURE_MODULES:  # all cogs resident, like the real process
    __import__(f"features.{_m}")


def vm_hwm_kb(pid="self"):
    try:
        for line in open(f"/proc/{pid}/status"):
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    except OSError:
        pass
    return 0


class FakeOpenAI:
    """First call of a turn asks for a tool, second answers. Latency 20 ms."""

    def __init__(self):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kw):
        await asyncio.sleep(0.02)
        last = kw["messages"][-1]["role"]
        if last == "tool":
            msg = SimpleNamespace(content="xong", tool_calls=None)
        else:
            tc = SimpleNamespace(id="c1", function=SimpleNamespace(name="rank_help", arguments="{}"))
            msg = SimpleNamespace(content=None, tool_calls=[tc])
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=msg)])


class Mem:
    """Storage as a store of VM-level numbers."""
    lags = []


async def ticker(stop):
    while not stop.is_set():
        t = time.perf_counter()
        await asyncio.sleep(0.05)
        Mem.lags.append(max(0.0, time.perf_counter() - t - 0.05))


def fake_message(guild_id, uid):
    m = MagicMock()
    m.content = "/beanie hi"
    m.author.id, m.author.display_name, m.author.bot = uid, f"u{uid}", False
    m.guild.id = guild_id
    typing = MagicMock()
    typing.__aenter__ = AsyncMock(return_value=None)
    typing.__aexit__ = AsyncMock(return_value=False)
    m.channel.typing = MagicMock(return_value=typing)
    m.channel.send = AsyncMock()
    m.reply = AsyncMock()
    return m


def storage_work(storage, guilds, users):
    t = time.perf_counter()
    for g in range(1, guilds + 1):
        storage.save_voice_stats(g, {str(10_000 + u): float(u * 37 % 90_000) for u in range(users)})
        for u in range(0, users, 3):
            storage.add_coins(g, 10_000 + u, 5.0)
    for rnd in range(3):  # voice checkpoint-like rewrite + leaderboard queries
        for g in range(1, guilds + 1):
            stats = storage.load_voice_stats(g)
            storage.save_voice_stats(g, {k: v + 30 for k, v in stats.items()})
            storage.load_all_time_voice_stats(g)
            storage.get_coin_leaderboard(g, 10)
    for g in range(1, guilds + 1):
        storage.rollover_month(g, 2026, 11, {"last_reset_month": 12, "last_reset_year": 2026})
    return time.perf_counter() - t


async def chat_work(n, guilds):
    bot = MagicMock()
    feat = AIChatFeature.__new__(AIChatFeature)
    from unittest.mock import patch
    with patch.object(AIChatFeature, "cooldown_check") as task:
        task.start = MagicMock()
        AIChatFeature.__init__(feat, bot, FakeOpenAI(), BotConfig)
    t = time.perf_counter()
    msgs = []
    for i in range(n):
        g = 1 + i % guilds
        await feat.get_guild_queue(g).put((fake_message(g, 500 + i), "hi"))
        msgs.append(g)
    await asyncio.gather(*(feat.process_guild_queue(g) for g in set(msgs)))
    return time.perf_counter() - t


def ffmpeg_work(n, ffmpeg="ffmpeg"):
    mp3 = os.path.join(TMP, "tone.mp3")
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
                    "-y", mp3], check=True)
    t = time.perf_counter()
    # same shape as discord.FFmpegPCMAudio: 48k stereo s16le to a pipe; n sessions at once
    ps = [subprocess.Popen([ffmpeg, "-v", "error", "-i", mp3, "-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1"],
                           stdout=subprocess.PIPE) for _ in range(n)]
    peaks, total = [0] * n, 0
    live = set(range(n))
    while live:
        for i in list(live):
            chunk = ps[i].stdout.read(65536)
            peaks[i] = max(peaks[i], vm_hwm_kb(ps[i].pid))
            if not chunk:
                live.discard(i)
            total += len(chunk)
    for p in ps:
        p.wait()
    return time.perf_counter() - t, total, max(peaks), sum(peaks)


async def backup_work(storage):
    from core.object_store import get_object_store
    store = get_object_store()
    if store.configured and await store.ensure_bucket():
        t = time.perf_counter()
        key = await make_backup(storage, store, keep=3)
        print("backup uploaded to S3:", key in await store.list("backups/"))
        return time.perf_counter() - t, key

    class Sink:  # in-process store: measures VACUUM INTO + gzip without S3
        async def put_file(self, key, path, ct=None):
            with open(path, "rb") as f:
                self.size = len(f.read())
            return True

        async def list(self, prefix):
            return []

        async def delete(self, key):
            return True
    t = time.perf_counter()
    key = await make_backup(storage, Sink(), keep=3)
    return time.perf_counter() - t, key


async def amain(a):
    stop = asyncio.Event()
    tick = asyncio.create_task(ticker(stop))
    storage = BotConfig.get_storage()
    r = {}
    r["storage_s"] = await asyncio.to_thread(storage_work, storage, a.guilds, a.users)
    r["chat_s"] = await chat_work(a.chats, a.guilds)
    r["ffmpeg_s"], r["pcm_bytes"], r["ffmpeg_peak_kb"], r["ffmpeg_sum_kb"] = await asyncio.to_thread(ffmpeg_work, a.voice)
    r["backup_s"], r["backup_key"] = await backup_work(storage)
    stop.set()
    await tick
    BotConfig.close_storage()
    return r


def idle(seconds):
    import threading
    BotConfig.get_storage()

    async def run():
        stop = asyncio.Event()
        tick = asyncio.create_task(ticker(stop))
        end = time.monotonic() + seconds
        while time.monotonic() < end:  # heartbeat-like: tiny write every 20 s
            botmain.write_heartbeat(os.path.join(TMP, ".heartbeat"))
            await asyncio.sleep(min(20, max(0, end - time.monotonic())))
        stop.set()
        await tick
    asyncio.run(run())
    lags = sorted(Mem.lags)
    print(f"idle {seconds}s: peak_rss_kb={vm_hwm_kb()} threads={threading.active_count()} "
          f"loop_lag_p95_ms={(lags[int(len(lags) * 0.95)] * 1000 if lags else 0):.1f}")
    BotConfig.close_storage()
    shutil.rmtree(TMP, ignore_errors=True)
    return 0


def main():
    ap =argparse.ArgumentParser()
    ap.add_argument("--guilds", type=int, default=10)
    ap.add_argument("--users", type=int, default=300)
    ap.add_argument("--chats", type=int, default=200)
    ap.add_argument("--voice", type=int, default=3, help="concurrent ffmpeg decodes")
    ap.add_argument("--idle", type=float, default=0, help="import cogs and idle this many seconds")
    a = ap.parse_args()
    if a.idle:
        return idle(a.idle)
    wall = time.perf_counter()
    try:
        r = asyncio.run(amain(a))
    finally:
        db = os.path.join(TMP, "data", "beanie.sqlite3")
        db_kb = os.path.getsize(db) // 1024 if os.path.exists(db) else 0
        shutil.rmtree(TMP, ignore_errors=True)
    ru = resource.getrusage(resource.RUSAGE_SELF)
    lags = sorted(Mem.lags)
    p95 = lags[int(len(lags) * 0.95)] * 1000 if lags else 0
    ch = resource.getrusage(resource.RUSAGE_CHILDREN)
    print(f"workload: {a.guilds} guilds x {a.users} users, {a.chats} chats, db={db_kb}KB, ok={bool(r['backup_key'])}")
    print(f"timings: storage={r['storage_s']:.1f}s chat={r['chat_s']:.1f}s ffmpeg={r['ffmpeg_s']:.2f}s "
          f"(pcm {r['pcm_bytes']}B) backup={r['backup_s']:.2f}s")
    print(f"peak_rss_python_kb={vm_hwm_kb()} peak_rss_ffmpeg_kb={r['ffmpeg_peak_kb']} "
          f"ffmpeg_sum_kb={r['ffmpeg_sum_kb']} voice={a.voice} "
          f"loop_lag_p95_ms={p95:.1f} loop_lag_max_ms={(lags[-1] * 1000 if lags else 0):.1f}")
    print(f"cpu_s={ru.ru_utime + ru.ru_stime:.1f} wall_s={time.perf_counter() - wall:.1f} "
          f"children_maxrss_kb={ch.ru_maxrss}")
    return 0 if r["backup_key"] and r["pcm_bytes"] > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
