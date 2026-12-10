"""Single source of truth for the data the AI agent may query (read-only, scoped per request).

Edit this file to change what the agent can see. Anything not listed here is invisible:
chat_history, guild_state, guild_config, audit/log data, secrets.

scope = "guild"      -> rows WHERE guild_id = <current guild> (public inside the server)
scope = "guild_self" -> additionally WHERE user_id = <asker>   (own data only)
Column spec: (name, sql_type, description_vi, unit, example, expr). `expr` is the SQL over the
source table (default = name). Every user_id is exposed as INTEGER (CAST) so views join cleanly.
"""
import re
from dataclasses import dataclass

# Extra guild_ids whose rows are also visible (global events use guild_id 0).
_GLOBAL_GUILD_IDS = {"economy_events": (0,)}


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    desc: str
    unit: str = ""
    example: str = ""
    expr: str = ""  # SQL over the source table; "" -> same as name


@dataclass(frozen=True)
class Dataset:
    name: str
    table: str
    scope: str  # "guild" | "guild_self"
    purpose: str
    columns: tuple
    examples: tuple  # ((question_vi, sql), ...)

    def view_sql(self, guild_id: int, user_id: int, view_name: str = "") -> str:
        """CREATE TEMP VIEW text; ids are int() literals, never model text. `view_name` defaults to the dataset name."""
        g, u = int(guild_id), int(user_id)
        cols = ", ".join(f"{c.expr or c.name} AS {c.name}" for c in self.columns)
        if self.name in _GLOBAL_GUILD_IDS:
            where = f"guild_id IN ({g}, {', '.join(str(int(x)) for x in _GLOBAL_GUILD_IDS[self.name])})"
        else:
            where = f"guild_id = {g}"
        if self.scope == "guild_self":
            where += f" AND user_id = {u}"
        return f"CREATE TEMP VIEW {view_name or self.name} AS SELECT {cols} FROM main.{self.table} WHERE {where}"

    def source_columns(self) -> frozenset:
        """Base-table columns the view may read: identifiers in its exprs + the scope columns."""
        found = {"guild_id", "user_id"}
        for c in self.columns:
            found.update(re.findall(r"[A-Za-z_][A-Za-z_0-9]*", c.expr or c.name))
        return frozenset(found)


def _uid(desc="Discord user id (dùng để hỏi lại tên người)"):
    return Column("user_id", "INTEGER", desc, "", "123456789012345678", "CAST(user_id AS INTEGER)")


def _hours(desc="Số giờ voice", src="total_seconds"):
    return Column("hours", "REAL", desc, "giờ", "12.5", f"{src} / 3600.0")


_YM = (Column("archive_year", "INTEGER", "Năm của tháng đã lưu", "", "2026"),
       Column("archive_month", "INTEGER", "Tháng đã lưu (1-12)", "", "11"))

DATASETS = (
    Dataset(
        "voice_stats", "voice_stats", "guild",
        "Giờ voice THÁNG HIỆN TẠI của từng thành viên (reset mỗi tháng, tháng cũ nằm ở voice_stats_archive).",
        (_uid(), _hours("Giờ voice tháng này")),
        (("Ai voice nhiều nhất tháng này?",
          "SELECT user_id, ROUND(hours, 1) AS hours FROM voice_stats ORDER BY hours DESC LIMIT 5"),
         ("Bao nhiêu người đã voice trên 10 giờ tháng này?",
          "SELECT COUNT(*) AS n FROM voice_stats WHERE hours > 10")),
    ),
    Dataset(
        "voice_stats_archive", "voice_stats_archive", "guild",
        "Giờ voice của các THÁNG ĐÃ KẾT THÚC (mỗi tháng một dòng cho mỗi người).",
        (*_YM, _uid(), _hours("Giờ voice trong tháng đó")),
        (("Tháng 11/2026 ai voice nhiều nhất?",
          "SELECT user_id, ROUND(hours, 1) AS hours FROM voice_stats_archive "
          "WHERE archive_year = 2026 AND archive_month = 11 ORDER BY hours DESC LIMIT 5"),
         ("Tổng giờ voice cả server theo từng tháng?",
          "SELECT archive_year, archive_month, ROUND(SUM(hours), 1) AS hours FROM voice_stats_archive "
          "GROUP BY archive_year, archive_month ORDER BY archive_year, archive_month")),
    ),
    Dataset(
        "economy_accounts", "economy_accounts", "guild",
        "Số dư coin của từng thành viên.",
        (_uid(), Column("coins", "REAL", "Số dư coin", "coin", "1250.5")),
        (("Ai giàu nhất?", "SELECT user_id, ROUND(coins) AS coins FROM economy_accounts ORDER BY coins DESC LIMIT 5"),
         ("Tổng coin trong server?", "SELECT ROUND(SUM(coins)) AS total_coins FROM economy_accounts")),
    ),
    Dataset(
        "competitors", "competitors", "guild",
        "Những người đã tham gia cuộc thi voice tracking (không có thông tin kênh riêng).",
        (_uid(),),
        (("Có bao nhiêu người đang thi?", "SELECT COUNT(*) AS n FROM competitors"),),
    ),
    Dataset(
        "birthdays", "birthdays", "guild",
        "Sinh nhật đã đăng ký (chỉ ngày/tháng, không có năm).",
        (_uid(), Column("birthday", "TEXT", "Ngày sinh định dạng dd/mm", "", "25/12")),
        (("Ai sinh nhật tháng 12?", "SELECT user_id, birthday FROM birthdays WHERE birthday LIKE '%/12'"),),
    ),
    Dataset(
        "economy_events", "economy_events", "guild",
        "Sự kiện kinh tế (giảm giá / nhân coin) của server và sự kiện toàn cục, cả đang chạy lẫn đã qua.",
        (Column("id", "INTEGER", "Id sự kiện", "", "7"),
         Column("event_type", "TEXT", "Loại sự kiện", "", "discount"),
         Column("scope", "TEXT", "Phạm vi áp dụng ('all' hoặc nhóm item)", "", "all"),
         Column("value", "REAL", "Giá trị thô của sự kiện", "", "0.2"),
         Column("starts_at", "TEXT", "Bắt đầu (ISO 8601)", "", "2026-12-20T00:00:00+07:00"),
         Column("ends_at", "TEXT", "Kết thúc (ISO 8601)", "", "2026-12-27T00:00:00+07:00"),
         Column("reason", "TEXT", "Lý do/ghi chú", "", ""),
         Column("active", "INTEGER", "1 = còn bật, 0 = đã tắt", "", "1"),
         Column("mult", "REAL", "Hệ số nhân coin (1.0 = không đổi)", "x", "2.0"),
         Column("discount", "REAL", "Giảm giá shop (0.2 = giảm 20%)", "tỉ lệ", "0.2"),
         Column("label", "TEXT", "Tên sự kiện", "", "Giáng Sinh")),
        (("Có sự kiện nào còn bật không?",
          "SELECT label, starts_at, ends_at, mult, discount FROM economy_events WHERE active = 1 ORDER BY starts_at"),),
    ),
    Dataset(
        "tracked_channels", "tracked_voice_channels", "guild",
        "Các kênh voice được theo dõi giờ hoạt động.",
        (Column("channel_id", "INTEGER", "Id kênh voice", "", "987654321"),
         Column("enabled", "INTEGER", "1 = đang theo dõi", "", "1"),
         Column("created_at", "INTEGER", "Thời điểm thêm (unix giây)", "giây", "1760000000")),
        (("Đang theo dõi những kênh nào?", "SELECT channel_id FROM tracked_channels WHERE enabled = 1"),),
    ),
    Dataset(
        "channel_stats", "channel_voice_stats", "guild",
        "Tổng giờ người dùng hoạt động trong từng kênh voice theo THÁNG (period dạng 'YYYY-MM', tháng hiện tại).",
        (Column("channel_id", "INTEGER", "Id kênh voice", "", "987654321"),
         Column("period", "TEXT", "Tháng, định dạng YYYY-MM", "", "2026-12"),
         _hours("Tổng giờ của mọi người trong kênh", "total_user_seconds")),
        (("Kênh nào sôi động nhất tháng 12/2026?",
          "SELECT channel_id, ROUND(hours, 1) AS hours FROM channel_stats WHERE period = '2026-12' "
          "ORDER BY hours DESC LIMIT 5"),),
    ),
    Dataset(
        "channel_stats_archive", "channel_voice_stats_archive", "guild",
        "Tổng giờ hoạt động của từng kênh voice trong các THÁNG ĐÃ KẾT THÚC.",
        (Column("channel_id", "INTEGER", "Id kênh voice", "", "987654321"), *_YM,
         _hours("Tổng giờ trong kênh tháng đó", "total_user_seconds")),
        (("Tổng giờ mỗi kênh trong các tháng đã qua?",
          "SELECT channel_id, ROUND(SUM(hours), 1) AS hours FROM channel_stats_archive "
          "GROUP BY channel_id ORDER BY hours DESC"),),
    ),
    Dataset(
        "my_purchases", "economy_purchases", "guild_self",
        "Các món người HỎI đã mua trong tháng (chỉ của chính họ). purchase_type: hours = giờ voice, "
        "entry_storage = KB entrance sound, say_tokens = ký tự /say.",
        (Column("month", "TEXT", "Tháng mua, định dạng YYYY-MM", "", "2026-12"),
         Column("purchase_type", "TEXT", "Loại: hours | entry_storage | say_tokens", "", "hours"),
         Column("purchase_value", "REAL", "Tổng số lượng đã mua (đơn vị theo purchase_type: giờ / KB / ký tự)", "", "5")),
        (("Tháng này tôi đã mua gì?", "SELECT purchase_type, purchase_value FROM my_purchases ORDER BY month DESC"),),
    ),
    Dataset(
        "my_entry_settings", "entry_settings", "guild_self",
        "Cài đặt entrance sound của người HỎI (chỉ của chính họ).",
        (Column("settings", "TEXT", "JSON cài đặt: enabled (bật/tắt), type (default|file|tts), text", "", '{"enabled": true, "type": "tts"}',
                "settings_json"),),
        (("Entrance sound của tôi đang bật không?", "SELECT settings FROM my_entry_settings"),),
    ),
)

CATALOG = {d.name: d for d in DATASETS}


def describe(dataset: str | None = None) -> str:
    """Vietnamese text for the describe_data tool: overview, or full detail of one dataset."""
    if dataset:
        d = CATALOG.get(str(dataset).strip().lower())
        if d is None:
            return f"Không có dataset '{str(dataset)[:40]}'. Có: {', '.join(CATALOG)}."
        lines = [f"{d.name}: {d.purpose}", f"Phạm vi: {'chỉ dữ liệu của chính người hỏi' if d.scope == 'guild_self' else 'cả server này'}.",
                 "Cột:"]
        for c in d.columns:
            unit = f" [đơn vị: {c.unit}]" if c.unit else ""
            lines.append(f"- {c.name} {c.type}{unit}: {c.desc}" + (f" (vd {c.example})" if c.example else ""))
        lines.append("Ví dụ:")
        lines.extend(f"- {q} -> {s}" for q, s in d.examples)
        return "\n".join(lines)
    lines = ["Các dataset (query_data tự giới hạn trong server này; gọi describe_data với dataset=tên để xem chi tiết cột):"]
    for d in DATASETS:
        lines.append(f"- {d.name}({', '.join(c.name for c in d.columns)}): {d.purpose}")
    lines.append("Lưu ý: cột hours đã là GIỜ (không phải giây). user_id là số, tên người sẽ được tra giúp.")
    return "\n".join(lines)
