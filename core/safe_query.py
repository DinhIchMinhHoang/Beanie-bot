"""Run one model-written, read-only SELECT over scoped TEMP VIEWS (see core.data_catalog).

Security is enforced here in code, never by the prompt:
  * separate read-only connection (mode=ro), one per call, always closed;
  * TEMP VIEWS (built from the catalog with int() literals) are the only readable objects;
  * a deny-by-default authorizer, plus a progress-handler timeout and SQLite size limits.
Sync module: callers use asyncio.to_thread.
"""
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from core.data_catalog import CATALOG

MAX_SQL_CHARS = 800
MAX_CELL_CHARS = 80
HEAP_LIMIT = 134_217_728  # 128 MiB per connection
_START = re.compile(r"(select|with)\b", re.IGNORECASE)
_INNER = re.compile(r"bb[0-9a-f]{12}_\w*", re.IGNORECASE)
_BAD_CHARS =re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # tab/newline/CR allowed
# Anything not listed is denied. No json_*, randomblob, zeroblob, load_extension, readfile, sqlite_*.
_FUNCTIONS = frozenset({
    "count", "sum", "avg", "min", "max", "total", "round", "abs", "lower", "upper", "length", "substr",
    "substring", "coalesce", "ifnull", "nullif", "iif", "date", "datetime", "time", "strftime", "julianday",
    "printf", "format", "typeof", "like", "glob", "instr", "trim", "ltrim", "rtrim", "replace", "group_concat",
    "row_number", "rank", "dense_rank", "ntile", "lag", "lead", "first_value", "last_value", "percent_rank",
    "cume_dist",
})
_VIEWS = {name: (d, d.source_columns()) for name, d in CATALOG.items()}


@dataclass
class QueryResult:
    columns: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    truncated: bool = False
    error: str = ""
    ms: int = 0

    def format(self, max_chars: int = 3500) -> str:
        """Compact text table (cell cap, total cap)."""
        if self.error:
            return f"Lỗi truy vấn: {self.error}"
        if not self.rows:
            return "(không có dòng nào)"
        lines = [" | ".join(_cell(c) for c in self.columns)]
        for row in self.rows:
            lines.append(" | ".join(_cell(v) for v in row))
        text, note = "\n".join(lines), ""
        if self.truncated:
            note = f"\n(đã cắt, chỉ hiện {len(self.rows)} dòng đầu)"
        if len(text) + len(note) > max_chars:
            text = text[: max_chars - len(note) - 12].rsplit("\n", 1)[0] + "\n…(đã cắt)"
        return text + note


def _cell(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, float):
        value = f"{value:.4g}" if abs(value) < 1e15 and value != int(value) else f"{value:.0f}"
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(value))
    return text if len(text) <= MAX_CELL_CHARS else text[: MAX_CELL_CHARS - 1] + "…"


def _validate(sql) -> str:
    """Return the cleaned statement or raise ValueError(short message)."""
    if not isinstance(sql, str):
        raise ValueError("sql phải là chuỗi")
    sql = sql.strip()
    if sql.endswith(";"):  # exactly one trailing ; is tolerated
        sql = sql[:-1].rstrip()
    if not sql:
        raise ValueError("sql rỗng")
    if len(sql) > MAX_SQL_CHARS:
        raise ValueError(f"sql dài quá {MAX_SQL_CHARS} ký tự")
    if _BAD_CHARS.search(sql):
        raise ValueError("sql chứa ký tự điều khiển")
    if ";" in sql:
        raise ValueError("chỉ được một câu lệnh")
    if "--" in sql or "/*" in sql:
        raise ValueError("không dùng comment")
    if not _START.match(sql):
        raise ValueError("chỉ cho phép SELECT hoặc WITH")
    if not sqlite3.complete_statement(sql + ";"):
        raise ValueError("câu lệnh chưa hoàn chỉnh (dấu nháy/ngoặc?)")
    return sql


def _make_authorizer(prefix):
    """`prefix` is a per-call random token naming the hidden inner views that alone may read base tables.

    SQLite reports a CTE name as the `source` of the reads inside it, exactly like a view name, so a
    model-written `WITH voice_stats AS (SELECT * FROM main.voice_stats)` would spoof a public view name.
    The inner view names are unguessable, so the model cannot spoof them.
    """
    ok, deny = sqlite3.SQLITE_OK, sqlite3.SQLITE_DENY

    def authorizer(action, arg1, arg2, dbname, source):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return ok
        if action == sqlite3.SQLITE_FUNCTION:
            return ok if str(arg2).lower() in _FUNCTIONS else deny
        if action == sqlite3.SQLITE_READ:
            if dbname is None:  # CTE / subquery pseudo-table: no schema, not a real table
                return ok
            name = str(arg1).lower()
            if dbname == "temp":  # public catalog views (from anywhere) or the hidden inner views
                return ok if name in _VIEWS or name.startswith(prefix) else deny
            src = str(source).lower()
            if dbname == "main" and src.startswith(prefix):  # base table read made inside an inner view
                entry = _VIEWS.get(src[len(prefix):])
                if entry and name == entry[0].table and (arg2 == "" or str(arg2).lower() in entry[1]):
                    return ok
        return deny

    return authorizer


def run_query(db_path, sql, guild_id, user_id, *, limit=50, timeout=2.0, max_chars=3500) -> QueryResult:
    """Never raises. Errors land in result.error (short, no paths)."""
    t0 = time.monotonic()
    res = QueryResult()
    conn = None
    try:
        sql = _validate(sql)
        guild_id, user_id = int(guild_id), int(user_id)
        conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0,
                               isolation_level=None, check_same_thread=True)
        # shortcut: hard_heap_limit needs SQLite >= 3.31; older builds silently ignore the pragma (no cap besides timeout).
        conn.execute(f"PRAGMA hard_heap_limit={HEAP_LIMIT}")
        conn.execute("PRAGMA temp_store=MEMORY")  # before the views: changing it drops existing temp objects
        prefix = f"bb{secrets.token_hex(6)}_"
        for ds in CATALOG.values():  # before the authorizer: views are ours
            conn.execute(ds.view_sql(guild_id, user_id, prefix + ds.name))
            conn.execute(f"CREATE TEMP VIEW {ds.name} AS SELECT * FROM {prefix}{ds.name}")
        for name, value in (("LENGTH", 4_096), ("SQL_LENGTH", 2_000), ("COMPOUND_SELECT", 5),
                            ("EXPR_DEPTH", 30), ("FUNCTION_ARG", 8), ("LIKE_PATTERN_LENGTH", 100),
                            ("VDBE_OP", 20_000)):
            conn.setlimit(getattr(sqlite3, f"SQLITE_LIMIT_{name}"), value)
        deadline = time.monotonic() + float(timeout)
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
        conn.set_authorizer(_make_authorizer(prefix))
        cur = conn.execute(f"SELECT * FROM (\n{sql}\n) LIMIT {int(limit) + 1}")
        res.columns = [c[0] for c in cur.description or ()]
        rows = cur.fetchmany(int(limit) + 1)
        res.truncated = len(rows) > limit
        res.rows = [tuple(r) for r in rows[:limit]]
    except ValueError as e:
        res.error = str(e)
    except sqlite3.DatabaseError as e:
        msg = str(e).lower()
        if "interrupted" in msg:
            res.error = "truy vấn quá lâu, đã bị dừng"
        elif "not authorized" in msg or "authorization" in msg or "prohibited" in msg:
            res.error = "không được phép truy cập (chỉ dùng các dataset từ describe_data)"
        elif "no such table" in msg or "no such column" in msg or "no such function" in msg:
            res.error = re.sub(r"\s+", " ", str(e))[:120] + " (xem describe_data)"
        else:
            res.error = "SQL không hợp lệ: " + re.sub(r"\s+", " ", str(e))[:120]
    except Exception as e:  # sqlite3.Error, OverflowError, ...
        res.error = f"truy vấn thất bại ({type(e).__name__})"
    finally:
        res.error = _INNER.sub("?", res.error)  # never leak the per-call hidden view names
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        res.ms = int((time.monotonic() - t0) * 1000)
    return res
