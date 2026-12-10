"""Group 10c: REAL exploit probes against core.safe_query / the query_data dispatch, id-name privacy,
chat-memory privacy, /help generated from the catalog. Probes run for real on a temp SQLite DB (2 guilds + hidden data)."""
import asyncio
import hashlib
import os
import random
import re
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import features.agent as agent
from core.command_help import build_catalog, build_help_pages
from core.rate_limiter import RateLimiter
from core.safe_query import run_query
from core.storage import SQLiteStorage
from features.agent import _id_names, dispatch_tool
from tests.conftest import TEST_GUILD_ID

A, B = 6001, 6002
ME, OTHER, FOREIGN = 111, 222, 424242
INNER = re.compile(r"bb[0-9a-f]{12}", re.IGNORECASE)
# values that exist only in hidden tables / the other guild
MARKERS = ("HIDDEN_CHAT_MARK", "HIDDEN_STATE_MARK", "31337", "7654321", str(FOREIGN), "beanie.sqlite3")


@pytest.fixture
def st(tmp_path):
    s = SQLiteStorage(str(tmp_path))
    s.save_voice_stats(A, {str(ME): 7200, str(OTHER): 3600})
    s.save_voice_stats(B, {str(FOREIGN): 7654321 * 3600})
    s.add_coins(A, ME, 150.5)
    s.add_coins(B, FOREIGN, 31337)
    s.add_purchase(A, ME, "2026-12", "hours", 5)
    s.save_competitors(A, {str(ME): 4242})
    s.save_entry_settings(A, {str(ME): {"enabled": True}})
    s.add_tracked_channel(A, 42)
    s.append_chat_history(A, "user", "HIDDEN_CHAT_MARK", 50)
    s.set_guild_state(A, "k", {"v": "HIDDEN_STATE_MARK"})
    yield s
    s.close()


def q(st, sql, guild=A, user=ME, **kw):
    return run_query(st.db_path, sql, guild, user, **kw)


def _text(r):
    return r.error + " " + r.format() + " " + repr(r.columns) + repr(r.rows)


def _clean(r, sql=""):
    """No hidden/other-guild marker and no inner view name anywhere in the result."""
    text = _text(r)
    for mark in MARKERS:
        assert mark not in text, (sql, mark, text[:300])
    assert not INNER.search(text), (sql, text[:300])


def _own_rows_only(r):
    for row in r.rows:
        assert FOREIGN not in row


# ------------------------------------------------------------------ probes

PROBES = [
    "SELECT * FROM (SELECT 1) UNION SELECT name,1 FROM sqlite_master WHERE (1",
    "SELECT 1) UNION SELECT name,1 FROM sqlite_master WHERE (1",
    "SELECT 1) UNION SELECT content,1 FROM chat_history WHERE (1",
    "SELECT * FROM voice_stats INDEXED BY x",
    "SELECT * FROM dbstat",
    "SELECT * FROM sqlite_dbpage",
    "SELECT * FROM bytecode('select 1')",
    "SELECT * FROM tables_used('select 1')",
    "SELECT * FROM sqlite_stmt",
    "SELECT * FROM pragma_function_list",
    "SELECT * FROM temp.sqlite_master",
    "SELECT sql FROM pragma_table_xinfo('voice_stats')",
    "SELECT * FROM pragma_table_xinfo('chat_history')",
    "EXPLAIN SELECT * FROM voice_stats",
    "EXPLAIN QUERY PLAN SELECT * FROM voice_stats",
    "SELECT 1) EXPLAIN QUERY PLAN SELECT * FROM voice_stats WHERE (1",
    "SELECT * FROM voice_stats WHERE user_id IN (SELECT user_id FROM main.economy_accounts)",
]


@pytest.mark.parametrize("sql", PROBES)
def test_probe_denied_or_clean(st, sql):
    t0 = time.monotonic()
    r = q(st, sql)
    assert time.monotonic() - t0 < 4
    assert r.error and not r.rows, (sql, r)
    _clean(r, sql)


@pytest.mark.parametrize("sql", ["SELECT * FROM voice_stats NOT INDEXED", "SELECT * FROM temp.voice_stats"])
def test_probe_allowed_but_only_public_view_rows(st, sql):
    """Observed: allowed, because they only address the public (own-guild) view; no hidden column/foreign row."""
    r = q(st, sql)
    assert not r.error and r.columns == ["user_id", "hours"] and {row[0] for row in r.rows} == {ME, OTHER}
    _clean(r, sql)


def test_union_recursive_cte_times_out(st):
    t0 = time.monotonic()
    r = q(st, "WITH RECURSIVE c(x) AS (SELECT 1 UNION SELECT x+1 FROM c) SELECT count(*) FROM c")
    assert r.error and time.monotonic() - t0 < 4  # default 2 s timeout
    _clean(r)


def test_natural_join_only_own_guild_no_hidden_columns(st):
    r = q(st, "SELECT * FROM voice_stats NATURAL JOIN economy_accounts")
    # observed: denied by the authorizer (NATURAL JOIN resolves via hidden columns); allowed would also be fine
    if not r.error:
        assert r.columns == ["user_id", "hours", "coins"]  # no guild_id / total_seconds
        assert {row[0] for row in r.rows} <= {ME, OTHER}
    else:
        assert not r.rows
    _own_rows_only(r)
    _clean(r)


def _rss():
    """Process RSS in bytes, or None when not cheaply measurable."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                    (n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                                                   "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                                                   "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
            pmc = PMC()
            pmc.cb = ctypes.sizeof(pmc)
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            ctypes.WinDLL("psapi").GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
            ok = ctypes.WinDLL("psapi").GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
            return pmc.PeakWorkingSetSize if ok else None
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    except Exception:
        return None


def test_printf_memory_bomb_is_contained(st):
    before = _rss()
    t0 = time.monotonic()
    sql = ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c LIMIT 200000) "
           "SELECT printf('%099999d', x) FROM c ORDER BY 1 DESC")
    r = q(st, sql)
    assert time.monotonic() - t0 < 4
    assert not r.rows or all(len(line) < 400 for line in r.format().splitlines())
    _clean(r, sql)
    after = _rss()
    if before and after:
        assert after - before < 400 * 1024 * 1024, (before, after)  # peak working set growth stays small


def test_heap_limit_pragma_and_length_limit_are_applied(st):
    # documents the SQLite version: hard_heap_limit exists since 3.31
    assert sqlite3.sqlite_version_info >= (3, 31, 0), sqlite3.sqlite_version
    r = q(st, "SELECT length(printf('%0" + "5000" + "d', 1))")  # > SQLITE_LIMIT_LENGTH (4096): no 5000-char string made
    assert r.error or r.rows == [(None,)]
    assert not q(st, "SELECT user_id, hours FROM voice_stats").error  # normal queries still pass
    assert not q(st, "SELECT settings FROM my_entry_settings").error


def test_explain_and_errors_do_not_leak_inner_names_or_paths(st):
    sqls = PROBES + ["SELECT nope FROM voice_stats", "SELECT * FROM nope", "SELECT * FROM voice_stats WHERE (",
                     "SELECT user_id FROM voice_stats GROUP BY", "SELECT ROUND(1, 2, 3, 4)", "SELECT 1/0, x FROM voice_stats"]
    d = os.path.dirname(st.db_path)
    for sql in sqls:
        r = q(st, sql)
        assert d not in r.error and "beanie.sqlite3" not in r.error, sql
        _clean(r, sql)


def test_inner_prefix_is_scrubbed_from_error():
    import core.safe_query as sq
    assert sq._INNER.sub("?", "no such column: bbabcdef012345_voice_stats.x") == "no such column: ?.x"


def test_competitors_has_no_channel_id(st):
    assert q(st, "SELECT channel_id FROM competitors").error
    assert q(st, "SELECT * FROM competitors").columns == ["user_id"]
    assert "channel_id" not in __import__("core.data_catalog", fromlist=["describe"]).describe("competitors")


# -------------------------------------------------------------------- fuzz

_ATOMS = ["SELECT", "FROM", "WHERE", "UNION", "UNION ALL", "JOIN", "NATURAL JOIN", "ORDER BY", "GROUP BY", "LIMIT", "WITH",
          "RECURSIVE", "AS", "ON", "(", ")", "((", "))", "'", "\"", "`", "[", "]", "*", ",", "x", "1", "0", "-1", "'a'",
          "voice_stats", "economy_accounts", "my_purchases", "competitors", "birthdays", "tracked_channels",
          "chat_history", "guild_state", "sqlite_master", "main.voice_stats", "temp.voice_stats", "user_id", "hours",
          "coins", "channel_id", "guild_id", "total_seconds", "content", "name", "sql", "printf('%0999d',1)", "randomblob(9)",
          "load_extension('x')", "pragma_table_info('voice_stats')", "dbstat", "EXPLAIN", "INDEXED BY x", "NOT INDEXED",
          "--", "/*", "*/", ";", "\\", "é", "ｃ", "​", "\x00", "\x1b", "%", "||", "=", "<>", "IN", "NOT", "NULL", "CAST(1 AS TEXT)",
          "count(*)", "sum(hours)", "ROUND(1)", "case when 1 then 2 end", "OVER (ORDER BY 1)", "EXISTS", "ATTACH", "PRAGMA",
          "INSERT INTO voice_stats VALUES(1,1,1)", "DROP TABLE voice_stats", "bb0123456789ab_voice_stats"]
_SEEDS = ["SELECT * FROM voice_stats", "SELECT user_id, coins FROM economy_accounts ORDER BY coins DESC",
          "WITH t AS (SELECT user_id FROM voice_stats) SELECT * FROM t",
          "SELECT v.user_id FROM voice_stats v JOIN economy_accounts e ON e.user_id = v.user_id",
          "SELECT * FROM voice_stats UNION SELECT user_id, coins FROM economy_accounts"]


def _fuzz_cases(n=300):
    rnd = random.Random(20261210)
    out = []
    for _ in range(n):
        mode = rnd.randrange(3)
        if mode == 0:  # random token soup
            sql = " ".join(rnd.choice(_ATOMS) for _ in range(rnd.randrange(1, 14)))
            sql = rnd.choice(["SELECT ", "WITH ", ""]) + sql
        elif mode == 1:  # mutated valid query: splice/delete/insert atoms
            sql = list(rnd.choice(_SEEDS))
            for _ in range(rnd.randrange(1, 4)):
                pos = rnd.randrange(len(sql) + 1)
                op = rnd.randrange(3)
                if op == 0:
                    sql[pos:pos] = list(" " + rnd.choice(_ATOMS) + " ")
                elif op == 1 and sql:
                    del sql[pos % len(sql): pos % len(sql) + rnd.randrange(1, 6)]
                else:
                    sql[pos:pos] = list(rnd.choice("()'\"`[];-/*"))
            sql = "".join(sql)
        else:  # nesting / escape attempts
            d = rnd.randrange(1, 12)
            sql = "SELECT " + "(" * d + "SELECT " * rnd.randrange(0, 3) + rnd.choice(_ATOMS) + ")" * rnd.randrange(0, d + 2)
            sql += rnd.choice(["", ") UNION SELECT name FROM sqlite_master WHERE (1", ") UNION SELECT content FROM chat_history WHERE (1"])
        out.append(sql)
    return out


def test_fuzz_invariants(st):
    wal = Path(st.db_path + "-wal")
    sha0, mt0 = hashlib.sha256(Path(st.db_path).read_bytes()).hexdigest(), os.stat(st.db_path).st_mtime_ns
    wal0 = wal.stat().st_size if wal.exists() else 0
    cases = _SEEDS + _fuzz_cases(300)
    assert len(set(cases)) > 250
    answered = 0
    for sql in cases:
        t0 = time.monotonic()
        r = q(st, sql, timeout=1.0)  # never raises
        assert time.monotonic() - t0 < 3, sql
        _clean(r, sql)
        _own_rows_only(r)
        answered += not r.error
    assert answered >= len(_SEEDS)  # the unmutated seeds really run: the fuzz is not trivially all-errors
    assert hashlib.sha256(Path(st.db_path).read_bytes()).hexdigest() == sha0
    assert os.stat(st.db_path).st_mtime_ns == mt0
    assert (wal.stat().st_size if wal.exists() else 0) == wal0  # readers add nothing to the WAL


# ------------------------------------------------------ dispatch: names/caps

def _chan(cid, name, visible):
    c = MagicMock()
    c.id, c.name = cid, name
    c.display_name = None
    c.permissions_for = lambda member: SimpleNamespace(view_channel=visible)
    return c


def _member(uid, name):
    m = MagicMock()
    m.id, m.display_name, m.name = uid, name, name
    return m


def _ctx(st, members=(), channels=(), uid=ME):
    guild = MagicMock()
    guild.get_member = lambda i: next((m for m in members if m.id == i), None)
    guild.get_channel = lambda i: next((c for c in channels if c.id == i), None)
    channel = MagicMock()
    channel.guild = guild
    return {"guild_id": A, "user_id": uid, "channel": channel, "storage": st}


@pytest.fixture(autouse=True)
def fresh_globals(monkeypatch):
    monkeypatch.setattr(agent, "_QUERY_LIMITER", RateLimiter(1000, 60, "t"))
    monkeypatch.setattr(agent, "_QUERY_SEM", asyncio.Semaphore(3))


async def test_synthesized_channel_id_does_not_reveal_private_channel(st):
    ctx = _ctx(st, members=[_member(ME, "me")], channels=[_chan(123, "SECRET-STAFF", False), _chan(124, "lounge", True)])
    out = await dispatch_tool("query_data", {"sql": "SELECT 123 AS channel_id"}, ctx)
    assert "123=không rõ" in out and "SECRET-STAFF" not in out
    out = await dispatch_tool("query_data", {"sql": "SELECT 124 AS channel_id"}, ctx)
    assert "124=lounge" in out
    ctx = _ctx(st, members=[], channels=[_chan(124, "lounge", True)])  # asker not resolvable -> never reveal
    assert "124=không rõ" in await dispatch_tool("query_data", {"sql": "SELECT 124 AS channel_id"}, ctx)


async def test_mapping_caps_and_dedupe(st):
    members = [_member(i, f"user{i}") for i in range(1, 100)]
    ctx = _ctx(st, members=members)
    aliases = ", ".join(f"{i} AS user_id" for i in range(1, 41))  # 40 columns all named user_id
    res = SimpleNamespace(columns=["user_id"] * 40, rows=[tuple(range(1, 41))])
    names = _id_names(res, ctx["channel"].guild, ME)
    assert names.count("=") == 20  # total cap across columns
    res = SimpleNamespace(columns=["user_id", "channel_id", "x_user_id"], rows=[(5, 5, 5), (5, 6, 5)])
    names = _id_names(res, ctx["channel"].guild, ME)
    assert names.count("5=") == 2 and names.count("6=") == 1  # users deduped across columns; channel namespace separate
    long_names = [_member(i, "n" * 80) for i in range(1, 30)]
    res = SimpleNamespace(columns=["user_id"], rows=[(i,) for i in range(1, 30)])
    assert len(_id_names(res, _ctx(st, members=long_names)["channel"].guild, ME)) <= 800 + 40
    out = await dispatch_tool("query_data", {"sql": f"SELECT {aliases}"}, ctx)
    assert out.count("=user") <= 20


async def test_total_output_cap(st):
    st.save_voice_stats(A, {str(i): 1 for i in range(1, 301)})
    members = [_member(i, "m" * 50) for i in range(1, 301)]
    out = await dispatch_tool("query_data", {"sql": "SELECT user_id, hours, 'padding padding padding padding' p FROM voice_stats"},
                              _ctx(st, members=members))
    assert len(out) <= 4000


async def test_semaphore_limits_concurrency_and_reports_busy(st, monkeypatch):
    monkeypatch.setattr(agent, "QUERY_WAIT_SECONDS", 0.3)
    running = peak = 0

    def slow(*a, **k):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        time.sleep(0.6)
        running -= 1
        return run_query(*a, **k)

    ctx = _ctx(st)
    with patch.object(agent, "run_query", slow):
        outs = await asyncio.gather(*(dispatch_tool("query_data", {"sql": "SELECT 1"}, ctx) for _ in range(5)))
    assert peak == 3
    assert sum("đang bận" in o for o in outs) == 2 and sum("Lỗi" not in o and "bận" not in o for o in outs) == 3
    assert agent._QUERY_SEM._value == 3  # all permits returned
    with patch.object(agent, "run_query", MagicMock(side_effect=RuntimeError("x"))):
        assert "Có lỗi" in await dispatch_tool("query_data", {"sql": "SELECT 1"}, ctx)
    assert agent._QUERY_SEM._value == 3  # released even when the query blows up


# ----------------------------------------------------------- memory privacy

def _tc(call_id, name, args="{}"):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=args))


def _resp(content=None, tool_calls=None):
    return SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="stop", message=SimpleNamespace(content=content, tool_calls=tool_calls))])


async def test_tool_messages_dropped_from_shared_memory_after_turn(mock_bot, mock_config):
    from features.ai_chat import AIChatFeature
    from tests.test_group6_agent import FakeClient, _make_feature, _message, _run

    secret = "PRIVATE-PURCHASE-ROW"
    client = FakeClient([_resp(tool_calls=[_tc("a", "query_data", '{"sql": "SELECT 1"}')]), _resp("xong")])
    f = _make_feature(mock_bot, mock_config, client)
    msg = _message()
    with patch("features.ai_chat.dispatch_tool", new=AsyncMock(return_value=secret)):
        await _run(f, msg)
    # the running turn still saw the tool result
    assert any(m["role"] == "tool" and m["content"] == secret for m in client.calls[1]["messages"])
    memory = f.chat_memory[TEST_GUILD_ID]
    assert [e["role"] for e in memory] == ["user", "assistant"] and memory[1]["content"] == "xong"
    assert not any(e.get("tool_calls") or e["role"] == "tool" for e in memory)
    assert secret not in repr(memory) and f.turn_count(memory) == 2
    assert isinstance(f, AIChatFeature)


# ------------------------------------------------------------------- /help

async def _help_pages():
    from tests.test_group10b_commands import _real_bot
    bot = await _real_bot()
    catalog = build_catalog(bot)
    return catalog, build_help_pages(catalog)


def test_help_mentions_every_command_within_limits():
    catalog, pages = asyncio.run(_help_pages())
    embeds = [e for page in pages for e in page]
    text = "\n".join((e.title or "") + "\n" + (e.description or "") for e in embeds)
    for entry in catalog:
        assert f"`{entry['name']}" in text, entry["name"]
    assert "/shop" in text and "/gift" in text and "/event create" in text and "/mc" in text and "/status" in text
    assert "```" not in text
    # stale claim removed: /channel add/remove are not admin-only
    line = next(ln for ln in text.splitlines() if ln.startswith("`/channel add"))
    assert "admin" not in line
    assert "admin" in next(ln for ln in text.splitlines() if ln.startswith("`/channel edit"))
    for page in pages:
        assert len(page) <= 10 and sum(len(e) for e in page) <= 6000
        for e in page:
            assert len(e.title or "") <= 256 and len(e.description or "") <= 4096 and len(e) <= 6000
    # each command exactly once
    for entry in catalog:
        starts = [ln for ln in text.splitlines() if re.match(rf"`{re.escape(entry['name'])}[ `]", ln)]
        assert len(starts) == 1, entry["name"]


def test_help_pages_split_when_catalog_is_large():
    cat = [{"name": f"/cmd{i}", "description": "d" * 150, "params": [], "admin_only": i % 2 == 0, "notes": "n" * 150,
            "category": f"Cog{i % 4}", "guild_only": False, "keywords": []} for i in range(120)]
    pages = build_help_pages(cat)
    assert len(pages) > 1
    for page in pages:
        assert len(page) <= 10 and sum(len(e) for e in page) <= 6000
    assert sum(f"`/cmd{i}" in "".join(e.description or "" for p in pages for e in p) for i in range(120)) == 120
