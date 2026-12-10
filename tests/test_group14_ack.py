"""Group 14: every slash command must ack (defer/respond) before slow work; global ack safety net in main.py."""
import ast
import asyncio
import inspect
import logging
import textwrap
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands

from tests.test_group10b_commands import _real_bot

# Modules whose commands are fixed elsewhere (voice_track: other builder) or intentionally pure-UI (main /help).
NOT_OWNED = {"features.voice_track", "main", "__main__"}


@pytest.fixture(scope="module")
def real_bot():
    return asyncio.run(_real_bot())


def _leaf_callbacks(bot):
    out = []

    def visit(cmd):
        if isinstance(cmd, app_commands.Group):
            for sub in cmd.commands:
                visit(sub)
        else:
            out.append(("/" + cmd.qualified_name, cmd.callback))

    for cmd in bot.tree.get_commands():
        visit(cmd)
    for cmd in bot.commands:  # hybrid commands (/wipe)
        if cmd.cog is not None and getattr(cmd, "app_command", None) is not None:
            out.append(("/" + cmd.qualified_name, cmd.callback))
    return out


def _first_await(callback):
    """Source-order first Await in the function body (nested defs excluded) as a dotted call name."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(callback)))
    fn = tree.body[0]
    awaits = []

    def walk(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(child, ast.Await):
                awaits.append(child)
            walk(child)

    for stmt in fn.body:
        if isinstance(stmt, ast.Await):
            awaits.append(stmt)
        walk(stmt)
    if not awaits:
        return None
    first = min(awaits, key=lambda a: (a.lineno, a.col_offset))
    return ast.unparse(first.value.func) if isinstance(first.value, ast.Call) else ast.unparse(first.value)


ACK_CALLS = ("interaction.response.", "ctx.defer", "ctx.send")


def test_tree_is_classified(real_bot):
    cbs = _leaf_callbacks(real_bot)
    assert len(cbs) >= 25
    owned = [n for n, cb in cbs if cb.__module__ not in NOT_OWNED]
    assert {"/birthday", "/birthday_channel", "/channel add", "/channel list", "/wipe", "/eco", "/status"} <= set(owned)


def test_first_await_of_every_owned_command_is_an_ack(real_bot):
    bad = {}
    for name, cb in _leaf_callbacks(real_bot):
        if cb.__module__ in NOT_OWNED or name == "/help":  # /help: pure UI in main.py (stubbed here)
            continue
        first = _first_await(cb)
        if first is None or not first.startswith(ACK_CALLS):
            bad[name] = first
    assert not bad, f"commands whose first await is not an interaction ack (risks 'did not respond'): {bad}"


# ---- behaviour: defer first, then followup, with slow deps ----

def _iv(events, admin=True):
    i = MagicMock()
    i.guild_id = 1
    i.guild.id = 1
    i.guild.get_member = MagicMock(return_value=None)
    i.user.guild_permissions.administrator = admin
    i.sent = []

    async def defer(**kw):
        events.append("defer")

    async def send(*a, **kw):
        events.append("followup")
        i.sent.append(a)

    async def resp(*a, **kw):
        events.append("response")

    i.response.defer = defer
    i.followup.send = send
    i.response.send_message = resp
    return i


@pytest.mark.asyncio
async def test_birthday_list_defers_first_and_fetches_concurrently():
    from features.birthday import BirthdayFeature
    events = []
    iv = _iv(events)
    in_flight = peak = 0

    async def slow_fetch(uid):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return SimpleNamespace(display_name=f"U{uid}")

    iv.client.fetch_user = slow_fetch
    cfg = MagicMock()
    cfg.get_storage.return_value.load_birthdays.return_value = {str(n): "01/01" for n in range(1, 11)}
    f = BirthdayFeature.__new__(BirthdayFeature)
    f.bot, f.config = MagicMock(), cfg
    t0 = time.monotonic()
    await BirthdayFeature.birthday_cmd.callback(f, iv, "list")
    assert events == ["defer", "followup"]
    assert 1 < peak <= 5  # concurrent, bounded
    assert time.monotonic() - t0 < 0.4  # sequential would be 0.5s
    assert "U10" in iv.sent[0][0]


@pytest.mark.asyncio
async def test_birthday_list_timeout_falls_back_to_mentions(monkeypatch):
    import features.birthday as bd
    events = []
    iv = _iv(events)

    async def hang(uid):
        await asyncio.sleep(10)

    iv.client.fetch_user = hang
    real_wait_for = asyncio.wait_for
    monkeypatch.setattr(bd.asyncio, "wait_for", lambda aw, timeout: real_wait_for(aw, 0.05))
    f = bd.BirthdayFeature.__new__(bd.BirthdayFeature)
    f.bot, f.config = MagicMock(), MagicMock()
    f.config.get_storage.return_value.load_birthdays.return_value = {"7": "02/02"}
    await bd.BirthdayFeature.birthday_cmd.callback(f, iv, "list")
    assert events == ["defer", "followup"]


@pytest.mark.asyncio
async def test_birthday_add_and_channel_cmds_defer_first():
    from features.birthday import BirthdayFeature
    events = []
    f = BirthdayFeature.__new__(BirthdayFeature)
    f.bot, f.config = MagicMock(), MagicMock()
    f.config.get_storage.return_value.load_birthdays.return_value = {}
    member = MagicMock()
    member.id = 5
    await BirthdayFeature.birthday_cmd.callback(f, _iv(events), "add", member, "25/12")
    assert events == ["defer", "followup"]
    events.clear()
    await BirthdayFeature.birthday_channel_cmd.callback(f, _iv(events), "list", None)
    assert events == ["defer", "followup"]


@pytest.mark.asyncio
async def test_channel_commands_defer_first():
    import features.channel_track as ct
    events = []
    f = ct.ChannelTrackingFeature.__new__(ct.ChannelTrackingFeature)
    f.bot = MagicMock()
    storage = MagicMock()
    storage.load_tracked_channels.return_value = []
    f._get_storage = lambda: storage
    for cb, args in ((ct.ChannelTrackingFeature.channel_add, ("x",)), (ct.ChannelTrackingFeature.channel_remove, ("5",)),
                     (ct.ChannelTrackingFeature.channel_list, ()), (ct.ChannelTrackingFeature.channel_edit, ("5", 1.0))):
        events.clear()
        await cb.callback(f, _iv(events), *args)
        assert events == ["defer", "followup"], cb.name


@pytest.mark.asyncio
async def test_wipe_defers_before_clearing():
    from features.ai_chat import AIChatFeature
    order = []
    f = AIChatFeature.__new__(AIChatFeature)
    f.clear_memory = lambda gid: order.append("clear")
    ctx = MagicMock()
    ctx.author.guild_permissions.administrator = True
    ctx.defer = AsyncMock(side_effect=lambda **kw: order.append("defer"))
    ctx.send = AsyncMock(side_effect=lambda *a, **kw: order.append("send"))
    await AIChatFeature.wipe.callback(f, ctx)
    assert order == ["defer", "clear", "send"]


# ---- safety net (main.py) ----

@pytest.fixture(scope="module")
def m():
    import main
    return main


def _tree_iv(age_ms, done=False, cmd="birthday"):
    i = MagicMock()
    i.created_at = discord.utils.utcnow() - timedelta(milliseconds=age_ms)
    i.command = SimpleNamespace(qualified_name=cmd)
    i.guild_id, i.user.id = 11, 22
    i.response.is_done = MagicMock(return_value=done)
    i.response.send_message = AsyncMock()
    i.followup.send = AsyncMock()
    return i


def _notfound(code):
    exc = discord.NotFound(SimpleNamespace(status=404, reason="x"), {"code": code, "message": "Unknown interaction"})
    return exc


@pytest.mark.asyncio
async def test_slow_ack_probe(m, caplog):
    tree = m.BeanieTree.__new__(m.BeanieTree)
    caplog.set_level(logging.WARNING)
    assert await tree.interaction_check(_tree_iv(100)) is True
    assert "slow_ack" not in caplog.text
    assert await tree.interaction_check(_tree_iv(2500)) is True
    assert "slow_ack command=birthday age_ms=" in caplog.text


@pytest.mark.asyncio
async def test_on_error_unknown_interaction_is_warning_without_traceback(m, caplog):
    tree = m.BeanieTree.__new__(m.BeanieTree)
    caplog.set_level(logging.DEBUG)
    err = app_commands.CommandInvokeError(SimpleNamespace(name="birthday"), _notfound(10062))
    iv = _tree_iv(4000)
    await tree.on_error(iv, err)
    rec = [r for r in caplog.records if "ack_timeout" in r.getMessage()]
    assert len(rec) == 1 and rec[0].levelno == logging.WARNING and rec[0].exc_info is None
    assert "command=birthday guild=11 user=22 age_ms=" in rec[0].getMessage()
    iv.response.send_message.assert_not_called()
    iv.followup.send.assert_not_called()


@pytest.mark.asyncio
async def test_on_error_check_failure_is_info_and_replies_once(m, caplog):
    tree = m.BeanieTree.__new__(m.BeanieTree)
    caplog.set_level(logging.DEBUG)
    iv = _tree_iv(10)
    await tree.on_error(iv, app_commands.MissingPermissions(["administrator"]))
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert iv.response.send_message.await_args.kwargs["ephemeral"] is True
    assert "quyền" in iv.response.send_message.await_args.args[0]
    answered = _tree_iv(10, done=True)  # admin_only already replied: no second message
    await tree.on_error(answered, app_commands.CheckFailure())
    answered.response.send_message.assert_not_called()
    answered.followup.send.assert_not_called()


@pytest.mark.asyncio
async def test_on_error_generic_logs_and_replies(m, caplog):
    tree = m.BeanieTree.__new__(m.BeanieTree)
    err = app_commands.CommandInvokeError(SimpleNamespace(name="x"), RuntimeError("boom"))
    iv = _tree_iv(10)
    await tree.on_error(iv, err)
    assert [r for r in caplog.records if r.levelno == logging.ERROR and r.exc_info]
    iv.response.send_message.assert_awaited_once()
    done = _tree_iv(10, done=True)
    await tree.on_error(done, err)
    done.followup.send.assert_awaited_once()
    other = app_commands.CommandInvokeError(SimpleNamespace(name="x"), _notfound(50035))  # NotFound, other code
    iv2 = _tree_iv(10)
    await tree.on_error(iv2, other)
    iv2.response.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_reply_failure_never_raises(m):
    iv = _tree_iv(10)
    iv.response.send_message = AsyncMock(side_effect=_notfound(10062))
    await m._try_reply(iv, "x")


@pytest.mark.asyncio
async def test_loop_lag_monitor_logs_once_per_window(m, caplog):
    caplog.set_level(logging.WARNING)
    task = asyncio.create_task(m.monitor_loop_lag(interval=0.01, threshold_ms=50, log_every=30))
    await asyncio.sleep(0.03)
    time.sleep(0.2)  # block the loop
    await asyncio.sleep(0.03)
    time.sleep(0.2)  # second stall inside the 30 s window: suppressed
    await asyncio.sleep(0.03)
    task.cancel()
    assert caplog.text.count("loop_lag ms=") == 1


@pytest.mark.asyncio
async def test_lag_monitor_start_is_idempotent_and_close_stops_it(m):
    bot = m.BeanieBot(command_prefix="/", intents=discord.Intents.none())
    bot.start_lag_monitor()
    first = bot._lag_task
    bot.start_lag_monitor()
    assert bot._lag_task is first and not first.done()
    assert isinstance(bot.tree, m.BeanieTree)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    bot.start_lag_monitor()  # restarts only after the old one ended
    assert bot._lag_task is not first
    bot._lag_task.cancel()
