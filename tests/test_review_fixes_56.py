"""Review fixes for groups 5/6: RCON policy hardening, shutdown confirmation, tool caps, pending cap."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import features.minecraft as m
from core.mc_policy import DEFAULT_ALLOW, DEFAULT_DENY, check_rcon_command, parse_list
from features.agent import dispatch_tool
from features.ai_chat import AIChatFeature
from tests.test_group5_mc import _cfg, _cmd, _feat, _interaction
from tests.test_group6_agent import (
    FakeClient, _ctx, _make_feature, _message, _resp, _run, _tc, storage,  # noqa: F401 (fixture)
)


@pytest.mark.parametrize("cmd,ok", [
    ("effect give @a instant_damage 1 255", False),
    ("effect give bob speed 10 1", False),  # effect removed from allow list
    ("tp @a 0 -1000 0", False),
    ("tp bob 0 64 0", False),
    ("tp bob ~ ~ ~", False),
    ("tp bob alice", True),
    ("teleport bob alice", True),
    ("tp bob", False),
    ("tp bob alice carol", False),
    ("gamemode spectator @a", False),
    ("gamemode creative bob", True),
    ("give bob diamond 1", True),
    ("give @s diamond 1", False),
    ("xp set @a 0 levels", False),
    ("say hi @everyone", False),
    ("list", True),
])
def test_policy_review_table(cmd, ok):
    assert check_rcon_command(cmd)[0] is ok


def test_env_cannot_reallow_default_denied():
    assert check_rcon_command("op bob", allow=parse_list("op,list"), deny=None)[0] is False
    assert check_rcon_command("list", allow=parse_list("op,list"), deny=None)[0] is True
    assert check_rcon_command("say hi", allow=None, deny=parse_list("say"))[0] is False  # deny is a union
    assert "effect" not in DEFAULT_ALLOW and "op" in DEFAULT_DENY


def test_denial_echo_is_sanitized():
    ok, reason = check_rcon_command("evil<#123>" + "x" * 80)
    assert not ok and "<" not in reason and ">" not in reason and "#" not in reason
    assert len(reason) < 150


# ---------------------------------------------------------------- shutdown wait (fake clock)

@pytest.fixture
def clock(monkeypatch):
    t = [0.0]
    monkeypatch.setattr(m, "time", SimpleNamespace(
        monotonic=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s), time=lambda: t[0]))
    return t


def _no_ssh():
    return _feat(_cfg(MC_SSH_HOST_KEY_FINGERPRINT=None))


def test_no_ssh_needs_three_offline_polls_over_30s(monkeypatch, clock):
    srv = MagicMock()
    srv.status.side_effect = OSError("offline")
    monkeypatch.setattr(m.JavaServer, "lookup", lambda *a, **k: srv)
    assert _no_ssh().wait_for_mc_shutdown(45, 5, graceful_stop_sent=True) is True
    assert clock[0] >= 30
    clock[0] = 0
    assert _no_ssh().wait_for_mc_shutdown(20, 5, graceful_stop_sent=True) is False  # window too short


def test_no_ssh_online_or_unknown_resets_streak(monkeypatch, clock):
    srv = MagicMock()
    results = iter([OSError("x")] * 4 + [None] + [OSError("x")] * 3 + [ValueError("unknown")] + [OSError("x")] * 20)

    def status():
        r = next(results)
        if r is not None:
            raise r
    srv.status.side_effect = status
    monkeypatch.setattr(m.JavaServer, "lookup", lambda *a, **k: srv)
    # streak: 4 offline, online resets, 3 offline, unknown resets -> not enough left inside the window
    assert _no_ssh().wait_for_mc_shutdown(55, 5, graceful_stop_sent=True) is False


# ---------------------------------------------------------------- player count

async def test_rcon_player_count_raises_on_garbage_and_no_ssh_fabrication():
    f = _feat()
    f._rcon_raw = AsyncMock(return_value="garbage")
    with pytest.raises(RuntimeError):
        await f._rcon_player_count()
    f.async_vm_is_running = AsyncMock(return_value=True)
    f._mc_status = AsyncMock(side_effect=OSError("down"))
    f._ssh_run = MagicMock(return_value=(True, "active\n", ""))
    assert await f.async_get_player_count() is None


# ---------------------------------------------------------------- slash commands

def test_commands_guild_only():
    f = _feat()
    for name in ("start", "stop", "restart_mc", "mc", "status"):
        assert next(c for c in f.__cog_app_commands__ if c.name == name).guild_only is True


async def test_mc_denial_has_no_mentions_and_policy_inside_try():
    f = _feat()
    i = _interaction()
    await _cmd(f, "mc")(f, i, "say @everyone hi")
    kw = i.followup.send.call_args.kwargs
    assert kw["allowed_mentions"].everyone is False and "🚫" in i.followup.send.call_args[0][0]


async def test_status_rate_limited_and_vm_cached():
    f = _feat(compute=MagicMock())
    f.auto_shutdown_check.cancel()
    f.vm_is_running = MagicMock(return_value=True)
    f._rcon_raw = AsyncMock(return_value="There are 1 of a max of 20")
    f._azure_status_text = lambda: "VM running"
    i = _interaction(9)
    for _ in range(5):
        await _cmd(f, "status")(f, i)
    assert f.vm_is_running.call_count == 1  # cached across the 5 calls
    await _cmd(f, "status")(f, i)
    assert "quá nhanh" in i.followup.send.call_args[0][0]


async def test_auto_shutdown_skips_when_ctl_locked():
    f = _feat(compute=MagicMock())
    f.auto_shutdown_check.cancel()
    f.async_vm_is_running = AsyncMock(return_value=True)
    await f._ctl_lock.acquire()
    await f.auto_shutdown_check.coro(f)
    f.async_vm_is_running.assert_not_called()


async def test_rcon_audit_line(caplog):
    import logging
    f = _feat()
    f._rcon_raw = AsyncMock(return_value="ok")
    with caplog.at_level(logging.INFO, logger="features.minecraft"):
        await f.async_rcon_command("/list", user_id=7, guild_id=8)
    assert "mc_rcon user=7 guild=8 cmd=list" in caplog.text


# ---------------------------------------------------------------- agent tool

def _mc(vm=True, allowed=(True, 0.0)):
    mc = MagicMock()
    mc.config.RCON_ENABLED, mc.config.RCON_PASSWORD = True, "pw"
    mc._mc_limiter.is_allowed.return_value = allowed
    mc.async_vm_is_running = AsyncMock(return_value=vm)
    mc.async_rcon_command = AsyncMock(return_value="ok")
    return mc


async def test_tool_uses_limiter_and_fails_closed(storage):
    mc = _mc(allowed=(False, 12.0))
    res = await dispatch_tool("execute_mc_command", {"command": "list"}, _ctx(storage, 42, minecraft_feature=mc))
    assert "quá nhanh" in res
    mc.async_rcon_command.assert_not_called()
    mc = _mc(vm=None)
    res = await dispatch_tool("execute_mc_command", {"command": "list"}, _ctx(storage, 42, minecraft_feature=mc))
    mc.async_rcon_command.assert_not_called()
    assert "Không xác định" in res
    mc = _mc()
    await dispatch_tool("execute_mc_command", {"command": "list"}, _ctx(storage, 42, minecraft_feature=mc))
    assert mc.async_rcon_command.call_args.kwargs == {"timeout": 10, "user_id": 42, "guild_id": 1000}


async def test_gift_prompt_has_name_and_id_tail(storage):
    storage.add_coins(1000, 42, 1000.0)
    bob = MagicMock()
    bob.id, bob.display_name, bob.name, bob.mention, bob.bot = 123456789012, "bob", "bob", "<@123456789012>", False
    ctx = _ctx(storage, 42, [bob])
    await dispatch_tool("gift_coins", {"recipient": "bob", "amount": 10}, ctx)
    prompt = ctx["views"][0].prompt
    assert "bob" in prompt and "789012" in prompt and "<@" not in prompt


# ---------------------------------------------------------------- ai_chat

async def test_tool_calls_per_round_capped_without_orphans(mock_bot, mock_config):
    calls = [_tc(f"c{i}", "rank_help") for i in range(7)]
    client = FakeClient([_resp(tool_calls=calls), _resp("xong")])
    f = _make_feature(mock_bot, mock_config, client)
    await _run(f, _message())
    tool_msgs = [x for x in client.calls[1]["messages"] if x["role"] == "tool"]
    assert [t["tool_call_id"] for t in tool_msgs] == [f"c{i}" for i in range(7)]
    assert sum("bỏ qua" in t["content"] for t in tool_msgs) == 2


async def test_views_capped_to_three(mock_bot, mock_config):
    f = _make_feature(mock_bot, mock_config, FakeClient([_resp("x")]))
    import features.ai_chat as ac

    async def fake_dispatch(name, args, ctx):
        ctx["views"].extend([MagicMock(prompt="p") for _ in range(5)])
        return "ok"
    orig, ac.dispatch_tool = ac.dispatch_tool, fake_dispatch
    try:
        f.chain = SimpleNamespace(
            complete=AsyncMock(side_effect=[(_resp(tool_calls=[_tc("a", "rank_help")]), "m"), (_resp("done"), "m")]),
            report_good_output=lambda *_: None, report_bad_output=lambda *_: None)
        msg = _message()
        user_entry = f.add_to_memory(1000, "user", "hi", persist=False)
        _, views = await f._run_turn(msg.guild.id, msg, "hi", [], user_entry)
    finally:
        ac.dispatch_tool = orig
    assert len(views) == 3


async def test_pending_cap_per_user(mock_bot, mock_config):
    f = _make_feature(mock_bot, mock_config, FakeClient([_resp("x")]))
    f.ai_processing[1000] = True  # nothing consumes the queue
    msgs = [_message(uid=5) for _ in range(3)]
    for msg in msgs:
        msg.guild.id = 1000
        await f.on_message(msg)
    assert f.get_guild_queue(1000).qsize() == 2
    assert "2 yêu cầu" in msgs[2].reply.call_args[0][0]
    other = _message(uid=6)
    other.guild.id = 1000
    await f.on_message(other)
    assert f.get_guild_queue(1000).qsize() == 3
