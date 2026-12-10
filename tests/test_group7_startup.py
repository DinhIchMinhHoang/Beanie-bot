"""Group 7: logging pipeline, audit, heartbeat/healthcheck, startup once, graceful close, --check, safe config."""
import asyncio
import importlib.util
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from core import logging_setup as ls
from core.audit import audit
from core.storage import SQLiteStorage, env_int

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def logdir(tmp_path):
    """setup_logging on a tmp base dir (no console); always torn down."""
    log_dir = ls.setup_logging(str(tmp_path), secrets=["hunter2-literal"], console=False)
    yield Path(log_dir)
    ls.shutdown_logging()


# ----------------------------------------------------------------- rotation / retention / size cap

def _vn_ts(y, m, d, hh=0, mm=0):
    return ls.VN_TZ.localize(datetime(y, m, d, hh, mm)).timestamp()


def test_rotation_boundary_and_file_name_are_vn_midnight(tmp_path):
    h = ls.DailyFileHandler(str(tmp_path / "x.log"), backup_count=3)
    try:
        assert h.computeRollover(_vn_ts(2026, 3, 4, 23, 59)) == _vn_ts(2026, 3, 5)
        h.emit(logging.LogRecord("a", logging.INFO, "f", 1, "hello", None, None))
        h.rolloverAt = _vn_ts(2026, 3, 5)
        h.doRollover()
        assert (tmp_path / "x.log.2026-03-04").read_text(encoding="utf-8").strip() == "hello"
    finally:
        h.close()


def test_retention_keeps_only_backup_count_rotated_files(tmp_path):
    for day in range(1, 8):
        (tmp_path / f"x.log.2026-02-0{day}").write_text("old")
    h = ls.DailyFileHandler(str(tmp_path / "x.log"), backup_count=3)
    try:
        h.rolloverAt = _vn_ts(2026, 3, 5)
        h.doRollover()
    finally:
        h.close()
    left = sorted(p.name for p in tmp_path.glob("x.log.*"))
    assert left == ["x.log.2026-02-06", "x.log.2026-02-07", "x.log.2026-03-04"]


def test_size_cap_deletes_oldest_rotated_first_and_keeps_active(tmp_path):
    now = time.time()
    for name, age in (("beanie.log.2026-01-01", 500), ("beanie.log.2026-01-02", 400),
                      ("errors.log.2026-01-03", 300), ("beanie.log.2026-01-04", 200)):
        p = tmp_path / name
        p.write_bytes(b"x" * 100)
        os.utime(p, (now - age, now - age))
    (tmp_path / "beanie.log").write_bytes(b"x" * 100)
    os.utime(tmp_path / "beanie.log", (now - 9999, now - 9999))  # oldest of all, but active: never deleted
    deleted = ls.sweep_logs(str(tmp_path), 250)
    assert deleted == ["beanie.log.2026-01-01", "beanie.log.2026-01-02", "errors.log.2026-01-03"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["beanie.log", "beanie.log.2026-01-04"]
    assert ls.sweep_logs(str(tmp_path), 10**9) == []


# ----------------------------------------------------------------- redaction

@pytest.mark.parametrize("raw,secret", [
    # fake secrets are assembled at runtime so no literal token-shaped string is committed (GitHub push protection)
    ("tok " + "MTIzNDU2Nzg5MDEyMzQ1Njc4OQ" + "." + "GabcDe" + "." + "abcdefghijklmnopqrstuvwxyz1" + " end", "GabcDe"),
    ("key " + "sk-or-" + "v1-abcdef0123456789abcdef0123456789" + " end", "abcdef0123456789"),
    ("key " + "sk-" + "ABCDEFGHIJKLMNOP1234" + " end", "ABCDEFGHIJKLMNOP1234"),
    ("login password=hunter2 ok", "hunter2"),
    ("AZURE_CLIENT_SECRET=s3cr3tvalue", "s3cr3tvalue"),
    ("cfg token='abc def' x", "abc def"),
    ("Authorization: Bearer abc.DEF-123_xyz== next", "abc.DEF-123_xyz"),
    ("env leak hunter2-literal here", "hunter2-literal"),
])
def test_redaction_patterns(raw, secret):
    f = ls.RedactFilter(["hunter2-literal", "ab"])  # too-short secrets are ignored
    out = f.redact(raw)
    assert secret not in out and "***" in out
    assert f.redact("ab cd normal text 123") == "ab cd normal text 123"


def test_redaction_end_to_end_in_files(logdir):
    logging.getLogger("t").warning("boom %s password=%s", "x", "hunter2")
    try:
        raise ValueError("secret=topsecret99")
    except ValueError:
        logging.getLogger("t").error("failed", exc_info=True)
    ls.shutdown_logging()
    for name in ("beanie.log", "errors.log"):
        text = (logdir / name).read_text(encoding="utf-8")
        assert "hunter2" not in text and "topsecret99" not in text
    errors = (logdir / "errors.log").read_text(encoding="utf-8")
    assert "Traceback" in errors and "boom x" in errors


# ----------------------------------------------------------------- queue behaviour

def test_info_goes_to_beanie_log_only_and_listener_flushes_on_stop(logdir):
    logging.getLogger("t").info("just info")
    logging.getLogger("t").warning("a warning")
    ls.shutdown_logging()  # flushes the queue
    assert "just info" in (logdir / "beanie.log").read_text(encoding="utf-8")
    errors = (logdir / "errors.log").read_text(encoding="utf-8")
    assert "a warning" in errors and "just info" not in errors
    ls.shutdown_logging()  # idempotent


def test_slow_file_handler_does_not_block_caller():
    class Slow(logging.Handler):
        def __init__(self):
            super().__init__()
            self.seen = []

        def emit(self, record):
            time.sleep(0.05)
            self.seen.append(record.getMessage())

    slow = Slow()
    ls._install([slow])
    try:
        log = logging.getLogger("slowtest")
        start = time.monotonic()
        for i in range(20):
            log.info("m%d", i)
        assert time.monotonic() - start < 0.3  # 20 * 0.05 = 1s if it were synchronous
    finally:
        ls.shutdown_logging()
    assert len(slow.seen) == 20  # nothing lost on stop


# ----------------------------------------------------------------- audit

def test_audit_json_line_format_and_isolation(logdir):
    audit("purchase", user=5, note="x" * 500, pw="password=hunter2")
    logging.getLogger("t").info("normal line")
    ls.shutdown_logging()
    lines = (logdir / "audit.log").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["event"] == "purchase" and rec["user"] == "5"
    assert len(rec["note"]) == 300
    assert rec["ts"].endswith("+07:00") and datetime.fromisoformat(rec["ts"])
    assert "hunter2" not in lines[0]
    main_log = (logdir / "beanie.log").read_text(encoding="utf-8")
    assert "purchase" not in main_log and "normal line" in main_log


def test_audit_never_raises():
    class Bad:
        def __str__(self):
            raise RuntimeError("no str")

    audit("x", bad=Bad())  # no handlers configured, unprintable value
    audit(object(), a=1)


# ----------------------------------------------------------------- config / storage

def test_env_int_is_safe(monkeypatch):
    monkeypatch.setenv("T7_X", "abc")
    assert env_int("T7_X", 7) == 7
    monkeypatch.setenv("T7_X", "")
    assert env_int("T7_X", 7) == 7
    monkeypatch.setenv("T7_X", " 12 ")
    assert env_int("T7_X", 7) == 12
    monkeypatch.delenv("T7_X")
    assert env_int("T7_X", 7) == 7


def test_config_import_survives_bad_ints(tmp_path):
    env = dict(os.environ, GUILD_ID="not-a-number", RCON_PORT="x", AI_MAX_TOKENS="1.5", BEANIE_BASE_DIR=str(tmp_path))
    r = subprocess.run([sys.executable, "-c", "from core.config import BotConfig as B; print(B.GUILD_ID, B.RCON_PORT, B.AI_MAX_TOKENS)"],
                       cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["0", "25575", "400"]


def test_storage_call_timeout_and_slow_log(tmp_path, caplog):
    storage = SQLiteStorage(str(tmp_path))
    try:
        storage._call_timeout = 0.1
        with pytest.raises(TimeoutError, match="sleep timed out"):
            storage._call(asyncio.sleep(2))
        storage._call_timeout = 5
        with caplog.at_level(logging.WARNING):
            storage._call(asyncio.sleep(0.6))
        assert "storage_slow method=sleep" in caplog.text
        storage.load_state(1)  # still usable after a timeout
    finally:
        storage.close()


# ----------------------------------------------------------------- heartbeat / healthcheck

@pytest.fixture(scope="module")
def m():
    import main
    return main


def _healthcheck():
    spec = importlib.util.spec_from_file_location("healthcheck", ROOT / "docker" / "healthcheck.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_heartbeat_write_and_remove(m, tmp_path):
    path = str(tmp_path / "data" / ".heartbeat")
    m.write_heartbeat(path)
    assert abs(int(Path(path).read_text()) - time.time()) < 5
    m.remove_heartbeat(path)
    assert not os.path.exists(path)
    m.remove_heartbeat(path)  # idempotent


def test_healthcheck_logic(tmp_path, monkeypatch):
    hc = _healthcheck()
    p = tmp_path / "data" / ".heartbeat"
    assert hc.is_healthy(str(p)) is False  # missing
    p.parent.mkdir()
    p.write_text("1")
    assert hc.is_healthy(str(p)) is True
    old = time.time() - 200
    os.utime(p, (old, old))
    assert hc.is_healthy(str(p)) is False  # stale (>= 120 s)
    monkeypatch.setenv("BEANIE_BASE_DIR", str(tmp_path))
    assert hc.heartbeat_path() == str(p)
    monkeypatch.delenv("BEANIE_BASE_DIR")
    assert hc.heartbeat_path().replace("\\", "/") == "/app/data/.heartbeat"
    os.utime(p, None)
    monkeypatch.setenv("BEANIE_BASE_DIR", str(tmp_path))
    r = subprocess.run([sys.executable, str(ROOT / "docker" / "healthcheck.py")], env=dict(os.environ), timeout=30)
    assert r.returncode == 0


def test_heartbeat_loop_is_30s(m):
    assert m.heartbeat_loop.seconds == 30


# ----------------------------------------------------------------- startup once

@pytest.mark.asyncio
async def test_on_ready_runs_startup_work_once(m, monkeypatch):
    bot = m.bot
    channel = SimpleNamespace(send=AsyncMock())
    guild = SimpleNamespace(id=1, name="g", system_channel=channel, text_channels=[channel])
    monkeypatch.setattr(m.BeanieBot, "guilds", property(lambda self: [guild]))
    sync = AsyncMock(return_value=[])
    monkeypatch.setattr(bot.tree, "sync", sync)
    monkeypatch.setattr(m.BotConfig, "get_storage", MagicMock())
    setup = MagicMock()
    monkeypatch.setattr(m.BotConfig, "ensure_guild_setup", setup)
    monkeypatch.setattr(m.BotConfig, "ensure_guild_resources", AsyncMock())
    monkeypatch.setattr(m.BotConfig, "GUILD_ID", 0)
    monkeypatch.setattr(m, "cleanup_orphaned_files", MagicMock())
    patch_notes = AsyncMock()
    monkeypatch.setattr(m, "send_patch_notes", patch_notes)
    hb_start = MagicMock()
    monkeypatch.setattr(m.heartbeat_loop, "start", hb_start)
    monkeypatch.setattr(bot, "startup_done", False)

    await m.on_ready()
    await m.on_ready()  # reconnect
    assert sync.await_count == 1 and sync.await_args.kwargs == {}  # global sync only, once
    assert channel.send.await_count == 1
    assert patch_notes.await_count == 1
    assert hb_start.call_count == 1
    assert m.cleanup_orphaned_files.call_count == 1
    assert setup.call_count == 2  # guild setup still idempotently runs on every ready


@pytest.mark.asyncio
async def test_on_ready_syncs_single_guild_when_configured(m, monkeypatch):
    bot = m.bot
    monkeypatch.setattr(m.BeanieBot, "guilds", property(lambda self: []))
    sync = AsyncMock(return_value=[])
    monkeypatch.setattr(bot.tree, "sync", sync)
    monkeypatch.setattr(m.BotConfig, "get_storage", MagicMock())
    monkeypatch.setattr(m.BotConfig, "GUILD_ID", 42)
    monkeypatch.setattr(m, "cleanup_orphaned_files", MagicMock())
    monkeypatch.setattr(m, "send_patch_notes", AsyncMock())
    monkeypatch.setattr(m.heartbeat_loop, "start", MagicMock())
    monkeypatch.setattr(bot, "startup_done", False)
    await m.on_ready()
    assert sync.await_count == 2
    assert sync.await_args_list[1].kwargs["guild"].id == 42


@pytest.mark.asyncio
async def test_on_ready_storage_failure_does_not_start_heartbeat(m, monkeypatch):
    monkeypatch.setattr(m.BotConfig, "get_storage", MagicMock(side_effect=RuntimeError("db")))
    hb_start = MagicMock()
    monkeypatch.setattr(m.heartbeat_loop, "start", hb_start)
    monkeypatch.setattr(m.bot, "startup_done", False)
    await m.on_ready()
    assert hb_start.call_count == 0 and m.bot.startup_done is False


@pytest.mark.asyncio
async def test_critical_cog_failure_exits_1(m, monkeypatch):
    import features.voice_track as vt
    monkeypatch.setattr(vt, "VoiceTrackingFeature", MagicMock(side_effect=RuntimeError("boom")))
    with pytest.raises(SystemExit) as exc:
        await m.load_features()
    assert exc.value.code == 1


@pytest.mark.asyncio
async def test_non_critical_cog_failure_continues(m):
    def boom():
        raise RuntimeError("x")
    assert await m._add_cog("minecraft", boom) is None  # logged, no exit


def test_missing_privileged_intents(m):
    assert m.missing_privileged_intents(discord.Intents.default()) == ["members", "message_content"]
    assert m.missing_privileged_intents(m.bot.intents) == []


@pytest.mark.asyncio
async def test_help_has_monthly_reset_page(m):
    iv = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
    await m.help_command.callback(iv)
    embeds = iv.response.send_message.await_args.kwargs["embeds"]
    titles = [e.title for e in embeds]
    assert len(embeds) == 6 and "RANKING" in titles[4] and "MONTHLY RESET" in titles[5]
    assert "�" not in "".join(f.name for e in embeds for f in e.fields)


# ----------------------------------------------------------------- graceful close

@pytest.mark.asyncio
async def test_close_runs_every_step_once_in_order(m, monkeypatch):
    order = []

    class VoiceLike(commands.Cog):
        def cog_unload(self):
            order.append("voice_flush")

    b = m.BeanieBot(command_prefix="/", intents=discord.Intents.none())
    await b.add_cog(VoiceLike())

    async def drain(bot, timeout=5):
        order.append("ai_drain")
    monkeypatch.setattr(m, "drain_ai_queue", drain)
    monkeypatch.setattr(m.BotConfig, "close_storage", lambda: order.append("storage_close"))
    monkeypatch.setattr(m, "remove_heartbeat", lambda path: order.append("heartbeat_removed"))
    monkeypatch.setattr(m, "shutdown_logging", lambda: order.append("log_stop"))

    await b.close()
    await b.close()  # second call (e.g. SIGTERM + async-with exit) is a no-op
    assert order == ["ai_drain", "voice_flush", "storage_close", "heartbeat_removed", "log_stop"]
    assert b.shutting_down is True


@pytest.mark.asyncio
async def test_close_still_closes_storage_when_cog_unload_fails(m, monkeypatch):
    order = []
    b = m.BeanieBot(command_prefix="/", intents=discord.Intents.none())

    async def bad_close(self):
        raise RuntimeError("gateway")
    monkeypatch.setattr(commands.Bot, "close", bad_close)
    monkeypatch.setattr(m.BotConfig, "close_storage", lambda: order.append("storage_close"))
    monkeypatch.setattr(m, "remove_heartbeat", lambda path: order.append("hb"))
    monkeypatch.setattr(m, "shutdown_logging", lambda: order.append("log"))
    with pytest.raises(RuntimeError):
        await b.close()
    assert order == ["storage_close", "hb", "log"]


@pytest.mark.asyncio
async def test_drain_waits_for_ai_tasks_up_to_timeout(m):
    done = asyncio.Event()

    async def work():
        await asyncio.sleep(0.05)
        done.set()

    async def forever():
        await asyncio.sleep(30)

    t1, t2 = asyncio.ensure_future(work()), asyncio.ensure_future(forever())
    bot = SimpleNamespace(get_cog=lambda name: SimpleNamespace(_tasks={t1, t2}))
    start = time.monotonic()
    await m.drain_ai_queue(bot, timeout=0.3)
    assert done.is_set() and 0.25 < time.monotonic() - start < 2
    t2.cancel()


def test_voice_cog_unload_flushes_open_sessions():
    from features.voice_track import VoiceTrackingFeature
    feat = object.__new__(VoiceTrackingFeature)
    feat.voice_join_times = {1: {"5": 0.0}, 2: {}}
    feat._say_task = MagicMock()
    feat.checkpoint_voice_stats = MagicMock(side_effect=[RuntimeError("one guild fails"), None])
    VoiceTrackingFeature.cog_unload(feat)
    assert [c.args for c in feat.checkpoint_voice_stats.call_args_list] == [(1,), (2,)]
    feat._say_task.cancel.assert_called_once()


# ----------------------------------------------------------------- --check

def test_main_check_subprocess(tmp_path):
    env = dict(os.environ, BEANIE_BASE_DIR=str(tmp_path))
    env.pop("DISCORD_TOKEN", None)
    r = subprocess.run([sys.executable, "main.py", "--check"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "CHECK OK" in r.stdout and "[FAIL]" not in r.stdout
    for part in ("config", "feature imports", "storage", "ffmpeg", "data dir writable"):
        assert part in r.stdout
    assert (tmp_path / "data").is_dir()
