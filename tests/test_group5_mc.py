"""Group 5: Minecraft policy, shutdown confirmation, permissions."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.mc_policy import check_rcon_command, parse_list, DEFAULT_ALLOW, DEFAULT_DENY
from features.minecraft import MinecraftFeature, RconDenied, AsyncMCRcon, _fingerprint_matches

A, D = DEFAULT_ALLOW, DEFAULT_DENY


@pytest.mark.parametrize("cmd,ok", [
    ("list", True), ("/list", True), ("  LIST  ", True), ("time set day", True),
    ("say hello  world", True), ("whitelist list", True), ("gamemode creative Bob", True),
    ("op me", False), ("/op me", False), (" OP x", False), ("minecraft:op x", False),
    ("say hi\nstop", False), ("say hi\rstop", False), ("list\x00", False),
    ("list; stop", False), ("stop", False), ("kill @e", False), ("tellraw @a {}", False),
    ("whitelist add x", False), ("whitelist", False), ("gamerule doDaylightCycle false", False),
    ("", False), ("   ", False), ("/", False), ("say " + "a" * 300, False), (None, False),
    ("unknowncmd", False),
])
def test_policy_table(cmd, ok):
    got, reason = check_rcon_command(cmd, allow=A, deny=D)
    assert got is ok
    assert bool(reason) is (not ok)


def test_policy_env_override():
    assert check_rcon_command("op x", allow=parse_list("op"), deny=parse_list("list"))[0] is False  # env can't re-allow default-denied
    assert check_rcon_command("list", allow=parse_list("op"), deny=parse_list("list"))[0] is False
    assert parse_list("  ") is None and parse_list(None) is None
    assert parse_list(" /List, SAY ") == frozenset({"list", "say"})


def test_policy_reads_config_defaults(monkeypatch):
    from core.config import BotConfig
    monkeypatch.setattr(BotConfig, "MC_RCON_ALLOW", "list", raising=False)
    monkeypatch.setattr(BotConfig, "MC_RCON_DENY", None, raising=False)
    assert check_rcon_command("list")[0] is True
    assert check_rcon_command("time set day")[0] is False


@pytest.fixture(autouse=True)
def _no_stray_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # fake LAST_REQUEST_CHANNEL_FILE is cwd-relative


def _cfg(**kw):
    c = MagicMock()
    c.LAST_REQUEST_CHANNEL_FILE = "nonexistent_lrc.txt"
    c.SSH_HOST, c.SSH_USER, c.SSH_PASSWORD, c.MC_SSH_HOST_KEY_FINGERPRINT = "h", "u", "p", "SHA256:x"
    c.MC_SERVER_IP = "1.2.3.4"
    c.RCON_ENABLED, c.RCON_PASSWORD, c.RCON_HOST, c.RCON_PORT = True, "pw", "1.2.3.4", 25575
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _feat(cfg=None, compute=None):
    return MinecraftFeature(MagicMock(), compute, cfg or _cfg())


@pytest.mark.parametrize("seq,expected", [
    ([(True, "inactive\n", "")], True),
    ([(True, "failed\n", "")], True),
    ([(True, "dead", "")], True),
    ([(True, "active\n", "")], False),
    ([(True, "deactivating\n", "")], False),
    ([(True, "activating\n", "")], False),
    ([(False, "", "ssh boom")], False),
    ([(False, "inactive", "ssh boom")], False),
])
def test_wait_shutdown_ssh(seq, expected):
    f = _feat()
    f._ssh_run = MagicMock(side_effect=lambda *a, **k: seq[0])
    assert f.wait_for_mc_shutdown(0.05, 0.01) is expected


def test_wait_shutdown_ssh_exception_not_stopped():
    f = _feat()
    f._ssh_run = MagicMock(side_effect=RuntimeError("x"))
    assert f.wait_for_mc_shutdown(0.05, 0.01) is False


def test_wait_shutdown_eventually_stopped():
    f = _feat()
    seq = iter([(True, "deactivating", ""), (True, "deactivating", ""), (True, "inactive", "")])
    f._ssh_run = MagicMock(side_effect=lambda *a, **k: next(seq))
    assert f.wait_for_mc_shutdown(5, 0.01) is True


def test_wait_shutdown_no_ssh_requires_graceful(monkeypatch):
    f = _feat(_cfg(MC_SSH_HOST_KEY_FINGERPRINT=None))
    import features.minecraft as m
    srv = MagicMock()
    srv.status.side_effect = OSError("offline")
    monkeypatch.setattr(m.JavaServer, "lookup", lambda *a, **k: srv)
    assert f.wait_for_mc_shutdown(0.05, 0.01) is False  # no graceful stop -> not confirmed
    assert f.wait_for_mc_shutdown(0.05, 0.01, graceful_stop_sent=True) is False  # one offline poll is not enough
    srv.status.side_effect = None  # still online
    assert f.wait_for_mc_shutdown(0.05, 0.01, graceful_stop_sent=True) is False


async def test_azure_stop_requires_confirmation():
    compute = MagicMock()
    f = _feat(compute=compute)
    f.auto_shutdown_check.cancel()
    with pytest.raises(RuntimeError):
        f.azure_stop_vm()
    compute.virtual_machines.begin_deallocate.assert_not_called()
    f.azure_stop_vm(shutdown_confirmed=True)
    compute.virtual_machines.begin_deallocate.assert_called_once()


async def test_vm_is_running_tristate():
    compute = MagicMock()
    f = _feat(compute=compute)
    f.auto_shutdown_check.cancel()
    st = MagicMock(code="PowerState/running", display_status="VM running")
    compute.virtual_machines.get.return_value.instance_view.statuses = [MagicMock(code="ProvisioningState/succeeded"), st]
    assert f.vm_is_running() is True
    st.code, st.display_status = "PowerState/deallocated", "VM deallocated"
    assert f.vm_is_running() is False
    compute.virtual_machines.get.side_effect = RuntimeError("api")
    assert f.vm_is_running() is None
    assert _feat(compute=None).vm_is_running() is None


def _interaction(uid=1):
    i = MagicMock()
    i.user.id = uid
    i.channel_id = 5
    i.response.defer = AsyncMock()
    i.followup.send = AsyncMock()
    return i


def _cmd(f, name):
    return next(c for c in f.__cog_app_commands__ if c.name == name).callback


async def test_stop_unknown_vm_state_does_not_stop():
    f = _feat(compute=MagicMock())
    f.auto_shutdown_check.cancel()
    f.vm_is_running = lambda: None
    f._shutdown_minecraft = AsyncMock()
    i = _interaction()
    await _cmd(f, "stop")(f, i)
    f._shutdown_minecraft.assert_not_called()
    assert "already deallocated" not in i.followup.send.call_args[0][0]


async def test_stop_unconfirmed_keeps_vm():
    compute = MagicMock()
    f = _feat(compute=compute)
    f.auto_shutdown_check.cancel()
    f.vm_is_running = lambda: True
    f._shutdown_minecraft = AsyncMock(return_value=False)
    await _cmd(f, "stop")(f, _interaction())
    compute.virtual_machines.begin_deallocate.assert_not_called()


async def test_stop_confirmed_deallocates():
    compute = MagicMock()
    f = _feat(compute=compute)
    f.auto_shutdown_check.cancel()
    f.vm_is_running = lambda: True
    f._shutdown_minecraft = AsyncMock(return_value=True)
    await _cmd(f, "stop")(f, _interaction())
    compute.virtual_machines.begin_deallocate.assert_called_once()


async def test_control_cooldown_and_lock():
    f = _feat(compute=MagicMock())
    f.auto_shutdown_check.cancel()
    f.vm_is_running = lambda: False
    i = _interaction(7)
    await _cmd(f, "stop")(f, i)
    await _cmd(f, "stop")(f, i)  # same user, immediately -> cooldown
    assert "quá nhanh" in i.followup.send.call_args[0][0]
    await f._ctl_lock.acquire()
    i2 = _interaction(8)
    await _cmd(f, "stop")(f, i2)
    assert "thao tác" in i2.followup.send.call_args[0][0]


async def test_unconfigured_replies_and_no_task():
    cfg = _cfg(SSH_HOST=None, RCON_ENABLED=False, MC_SERVER_IP=None, RCON_HOST=None)
    f = _feat(cfg)
    assert not f.auto_shutdown_check.is_running()
    for name in ("start", "stop", "restart_mc", "status"):
        i = _interaction()
        await _cmd(f, name)(f, i)
        assert "chưa được cấu hình" in i.followup.send.call_args[0][0]
    i = _interaction()
    await _cmd(f, "mc")(f, i, "list")
    assert "chưa được cấu hình" in i.followup.send.call_args[0][0]


async def test_mc_denied_ratelimited_and_no_raw_error():
    f = _feat()
    f.vm_is_running = lambda: True
    f._rcon_raw = AsyncMock(return_value="There are 0 of a max")
    i = _interaction()
    await _cmd(f, "mc")(f, i, "op me")
    f._rcon_raw.assert_not_called()
    assert "🚫" in i.followup.send.call_args[0][0]

    f._rcon_raw = AsyncMock(side_effect=RuntimeError("SECRET-HOST-INFO"))
    i = _interaction(2)
    await _cmd(f, "mc")(f, i, "list")
    assert "SECRET" not in i.followup.send.call_args[0][0]

    f._rcon_raw = AsyncMock(return_value="ok")
    i = _interaction(3)
    for _ in range(10):
        await _cmd(f, "mc")(f, i, "list")
    await _cmd(f, "mc")(f, i, "list")
    assert "quá nhanh" in i.followup.send.call_args[0][0]


async def test_async_rcon_command_policy():
    f = _feat()
    f._rcon_raw = AsyncMock(return_value="ok")
    with pytest.raises(RconDenied):
        await f.async_rcon_command("stop")
    assert await f.async_rcon_command("/list") == "ok"
    f._rcon_raw.assert_awaited_once_with("list", timeout=10)


def test_last_request_channel_tolerates_bad_file(tmp_path):
    p = tmp_path / "lrc.txt"
    p.write_bytes(b"\xff\xfenot-a-number")
    assert _feat(_cfg(LAST_REQUEST_CHANNEL_FILE=str(p))).last_request_channel_id is None
    p.write_text("123")
    assert _feat(_cfg(LAST_REQUEST_CHANNEL_FILE=str(p))).last_request_channel_id == 123
    assert _feat(_cfg(LAST_REQUEST_CHANNEL_FILE=str(tmp_path / "none"))).last_request_channel_id is None


def test_ssh_disabled_without_fingerprint():
    f = _feat(_cfg(MC_SSH_HOST_KEY_FINGERPRINT=None))
    assert f.ssh_configured() is False
    assert f._ssh_run("x")[0] is False


def test_fingerprint_matching():
    import base64, hashlib
    key = MagicMock()
    key.asbytes.return_value = b"keybytes"
    d = hashlib.sha256(b"keybytes").digest()
    assert _fingerprint_matches(key, "SHA256:" + base64.b64encode(d).decode().rstrip("="))
    assert _fingerprint_matches(key, d.hex())
    assert not _fingerprint_matches(key, "SHA256:AAAA")
    assert not _fingerprint_matches(key, None)


async def test_rcon_auth_failure_closes_writer(monkeypatch):
    import struct
    reader = asyncio.StreamReader()
    body = struct.pack("<ii", -1, 2) + b"\x00\x00"
    reader.feed_data(struct.pack("<i", len(body)) + body)
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(return_value=(reader, writer)))
    with pytest.raises(PermissionError):
        async with AsyncMCRcon("h", "bad"):
            pass
    writer.close.assert_called_once()


# ---- permissions

def _inter(admin=False, guild=True, has_perms=True):
    i = MagicMock()
    i.user.id = 42
    i.guild = MagicMock() if guild else None
    if has_perms:
        i.user.guild_permissions.administrator = admin
    else:
        i.user = MagicMock(spec=["id"])
        i.user.id = 42
    i.response.is_done.return_value = False
    i.response.send_message = AsyncMock()
    return i


def _pred(deco):
    async def f():
        pass
    return deco(f).__discord_app_commands_checks__[0]


async def test_admin_only_dm_safe():
    from core.permissions import admin_only
    p = _pred(admin_only())
    i = _inter(guild=False)
    assert await p(i) is False
    i.response.send_message.assert_awaited()
    i = _inter(has_perms=False)
    assert await p(i) is False
    assert await p(_inter(admin=True)) is True
    assert await p(_inter(admin=False)) is False


async def test_guild_admin_or_self_fail_closed():
    from core.permissions import guild_admin_or_self
    p = _pred(guild_admin_or_self("member"))
    i = _inter()
    other = MagicMock(id=99)
    i.namespace = type("NS", (), {"member": other})()
    assert await p(i) is False
    me = MagicMock(id=42)
    i.namespace = type("NS", (), {"member": me})()
    assert await p(i) is True
    i = _inter(has_perms=False)
    i.namespace = type("NS", (), {"member": other})()
    assert await p(i) is False
