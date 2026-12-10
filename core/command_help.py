"""Live command catalog for the AI agent: built from the bot's real command tree, so it cannot drift from the code.

build_catalog(bot) -> list of entries; find_commands() searches them; render() prints one entry in Vietnamese.
Only things the tree cannot tell us live in KEYWORDS (search terms) and COMMAND_NOTES (inline admin checks, limits).
"""
import re
import unicodedata

from discord import app_commands

MAX_CHARS = 1800

# Search terms per command (Vietnamese + English). A test fails when a command in the real tree is missing here.
KEYWORDS = {
    "/rank": ["rank", "thứ hạng", "xếp hạng", "bảng xếp hạng", "giờ voice", "voice", "thi đua", "tham gia cuộc thi",
              "leaderboard", "competition", "join", "tham gia", "rời"],
    "/say": ["say", "đọc", "nói", "tts", "text to speech", "bot nói", "đọc to", "speak", "gold"],
    "/sync_roles": ["đồng bộ role", "cập nhật role", "role rank", "sync roles", "admin"],
    "/refresh_leaderboard": ["làm mới bảng xếp hạng", "cập nhật bảng xếp hạng", "refresh leaderboard", "admin"],
    "/admin_force_reset": ["reset tháng", "reset thủ công", "đặt lại tháng", "force reset", "monthly reset", "admin"],
    "/entry on": ["bật nhạc vào phòng", "âm thanh vào phòng", "nhạc chào", "entrance sound", "bật âm thanh", "diamond"],
    "/entry off": ["tắt nhạc vào phòng", "tắt âm thanh vào phòng", "tắt nhạc chào", "entrance sound", "diamond"],
    "/entry add": ["đổi nhạc vào phòng", "thêm nhạc vào phòng", "âm thanh vào phòng", "nhạc chào", "custom sound",
                   "tự chọn nhạc", "immortal"],
    "/entry upload": ["tải nhạc lên", "đổi nhạc vào phòng", "âm thanh vào phòng", "nhạc chào", "upload",
                      "file mp3", "file ogg", "custom sound", "immortal"],
    "/eco": ["coin", "số dư", "tiền", "tài khoản", "balance", "economy", "đã mua", "purchases", "kinh tế"],
    "/shop": ["mua", "cửa hàng", "vật phẩm", "buy", "shop", "item", "store", "mua giờ", "mua hàng"],
    "/gift": ["tặng", "chuyển coin", "chuyển tiền", "cho coin", "gift", "send coins", "transfer", "thuế"],
    "/richest": ["giàu nhất", "top coin", "bảng xếp hạng coin", "đại gia", "richest", "coin leaderboard"],
    "/event create": ["tạo sự kiện", "tạo event", "nhân đôi coin", "giảm giá shop", "x2 coin", "create event",
                      "coin multiplier", "shop discount", "admin"],
    "/event end": ["kết thúc sự kiện", "dừng event", "tắt event", "end event", "admin"],
    "/event list": ["lịch sự kiện", "sự kiện", "event", "lịch", "calendar", "đang diễn ra"],
    "/status": ["trạng thái server", "server minecraft", "minecraft", "máy chủ", "vm", "azure", "online", "status",
                "server đang chạy", "kiểm tra server"],
    "/start": ["bật server", "khởi động server", "mở server", "minecraft", "server", "bật", "start", "azure", "vm"],
    "/stop": ["tắt server", "dừng server", "minecraft", "server", "tắt", "stop", "azure", "vm"],
    "/restart_mc": ["khởi động lại server", "restart server", "minecraft", "server", "restart", "khởi động lại"],
    "/mc": ["lệnh minecraft", "gửi lệnh server", "rcon", "minecraft", "console", "time set day", "gamemode",
            "chạy lệnh", "command"],
    "/channel add": ["theo dõi kênh", "thêm kênh voice", "track channel", "tracking", "kênh voice", "giờ kênh"],
    "/channel remove": ["bỏ theo dõi kênh", "xóa kênh voice", "stop tracking", "untrack", "kênh voice"],
    "/channel list": ["danh sách kênh", "giờ kênh voice", "tổng giờ kênh", "channel hours", "kênh voice", "tracked channels"],
    "/channel edit": ["sửa giờ kênh", "chỉnh giờ kênh", "edit channel", "kênh voice", "admin"],
    "/birthday": ["sinh nhật", "đặt sinh nhật", "thêm sinh nhật", "danh sách sinh nhật", "birthday", "ngày sinh", "admin"],
    "/birthday_channel": ["kênh sinh nhật", "kênh thông báo sinh nhật", "birthday channel", "announcement", "admin"],
    "/wipe": ["xóa trí nhớ", "reset trí nhớ", "quên", "wipe", "memory", "xóa chat", "ai chat", "admin"],
    "/help": ["trợ giúp", "hướng dẫn", "danh sách lệnh", "lệnh", "help", "commands", "tất cả lệnh"],
}

# What the tree cannot show: admin checks done inside the command body, rank gates, cooldowns.
# Keep next to the code; "admin": True marks a command that is admin-only through an inline check.
COMMAND_NOTES = {
    "/rank": {"note": "action: add | remove | list | set | coin. Ai cũng dùng add/remove/list cho chính mình; "
                      "set (chỉnh giờ), coin (tặng coin) và thao tác lên người khác chỉ admin."},
    "/say": {"note": "Cần rank Gold trở lên. Cooldown 5 giây. Tối đa 50 ký tự."},
    "/entry on": {"note": "Cần rank Diamond trở lên."},
    "/entry off": {"note": "Cần rank Diamond trở lên."},
    "/entry add": {"note": "Cần rank Immortal trở lên."},
    "/entry upload": {"note": "Cần rank Immortal trở lên. File .mp3/.ogg tối đa 200KB."},
    "/gift": {"note": "Thuế 10%. Tối thiểu 10, tối đa 100000 coin."},
    "/status": {"note": "Giới hạn 5 lần/phút mỗi người."},
    "/start": {"note": "Mỗi người 1 lần/phút; chỉ một thao tác bật/tắt chạy cùng lúc."},
    "/stop": {"note": "Mỗi người 1 lần/phút; chỉ một thao tác bật/tắt chạy cùng lúc."},
    "/restart_mc": {"note": "Mỗi người 1 lần/phút; chỉ một thao tác bật/tắt chạy cùng lúc."},
    "/mc": {"note": "Giới hạn 10 lệnh/phút. Lệnh nguy hiểm (op, ban, stop...) bị từ chối."},
    "/channel edit": {"admin": True},
    "/birthday": {"admin": True, "note": "action: add (cần user + date dd/mm) hoặc list."},
    "/wipe": {"admin": True},
}

_STOP = set("""toi minh muon cho la co the can lam sao nao gi khong va cua di voi mot cai nay do thi ma duoc hay xin
i a an to the of for me my how do does what which is can want please you your in on it and or use command lenh dung
nhu nhung se bi da dang ve len xuong""".split())


def _norm(text):
    text = unicodedata.normalize("NFD", str(text).replace("đ", "d").replace("Đ", "D"))
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def _tokens(text):
    return [t for t in re.findall(r"[a-z0-9]+", _norm(text)) if len(t) > 1 and t not in _STOP]


def _check_info(check):
    """(admin?) for a command check we can recognise: project admin_only, or has_permissions(administrator=True)."""
    qn = getattr(check, "__qualname__", "")
    if getattr(check, "__module__", "") == "core.permissions" and qn.startswith("admin_only."):
        return True
    if qn.startswith("has_permissions."):
        cells = dict(zip(check.__code__.co_freevars, (c.cell_contents for c in (check.__closure__ or ()))))
        return bool((cells.get("perms") or {}).get("administrator"))
    return False


def _param(p):
    default = getattr(p, "default", None)
    return {
        "name": p.display_name,
        "description": "" if p.description in (None, "…") else p.description,  # discord fills "…" when missing
        "type": p.type.name.lower() if hasattr(p.type, "name") else str(p.type),
        "required": bool(p.required),
        "choices": [c.name for c in (p.choices or [])],
        "default": None if default is None or type(default).__name__ == "_MissingSentinel" else default,
    }


def _entry(name, description, params, guild_only, admin, category):
    note = COMMAND_NOTES.get(name, {})
    return {
        "name": name,
        "description": description or "",
        "params": params,
        "guild_only": bool(guild_only),
        "admin_only": bool(admin or note.get("admin")),
        "category": category,
        "notes": note.get("note", ""),
        "keywords": KEYWORDS.get(name, []),
    }


def build_catalog(bot):
    """Walk bot.tree (groups/subcommands) plus prefix/hybrid commands; leaf commands only."""
    cog_of = {}
    for cog in bot.cogs.values():
        for cmd in cog.walk_app_commands():
            cog_of[cmd.qualified_name] = type(cog).__name__
    out, seen = [], set()

    def visit(cmd):
        if isinstance(cmd, app_commands.Group):
            for sub in cmd.commands:
                visit(sub)
            return
        chain, node = [], cmd
        while node is not None:
            chain.append(node)
            node = getattr(node, "parent", None)
        guild_only = any(getattr(n, "guild_only", False) for n in chain)
        admin = any(
            (getattr(n, "default_permissions", None) is not None and n.default_permissions.administrator)
            for n in chain
        ) or any(_check_info(c) for c in getattr(cmd, "checks", []))
        name = "/" + cmd.qualified_name
        seen.add(name)
        owner = getattr(cmd, "binding", None)  # hybrid commands are not in cog.walk_app_commands()
        category = cog_of.get(cmd.qualified_name) or (type(owner).__name__ if owner is not None else "Core")
        out.append(_entry(name, cmd.description, [_param(p) for p in cmd.parameters], guild_only, admin, category))

    for cmd in bot.tree.get_commands():
        visit(cmd)
    for cmd in bot.commands:
        name = "/" + cmd.qualified_name
        if name in seen or (cmd.cog is None and cmd.name == "help"):  # default prefix help is replaced by tree /help
            continue
        app = getattr(cmd, "app_command", None)
        params = [_param(p) for p in app.parameters] if app is not None else []
        out.append(_entry(name, cmd.description or cmd.short_doc, params, bool(app and app.guild_only), False,
                          type(cmd.cog).__name__ if cmd.cog else "Core"))
    return sorted(out, key=lambda e: e["name"])


CATEGORY_TITLES = {
    "VoiceTrackingFeature": "🎤 Voice & xếp hạng", "EntryCommandsGroup": "🔊 Nhạc vào phòng",
    "EconomyFeature": "💰 Kinh tế", "ChannelTrackingFeature": "📊 Theo dõi kênh voice",
    "BirthdayFeature": "🎂 Sinh nhật", "MinecraftFeature": "🎮 Minecraft", "AIChatFeature": "🤖 AI chat",
    "AdminFeature": "🔧 Quản trị", "BackupFeature": "💾 Sao lưu", "Core": "ℹ️ Khác",
}
HELP_INTRO = ("Chat với Beanie bằng tin nhắn `/beanie <nội dung>` (không phải slash command; mỗi server có trí nhớ riêng). "
              "Rank mở khóa lệnh: Gold+ dùng /say, Diamond+ bật/tắt nhạc vào phòng, Immortal+ tự chọn nhạc.")
EMBED_DESC_MAX = 3800  # embed limit 4096
MESSAGE_CHARS_MAX = 5500  # Discord limit: 6000 chars across all embeds of one message


def _help_line(e):
    params = " ".join(f"<{p['name']}>" if p["required"] else f"[{p['name']}]" for p in e["params"])
    mark = " 🔒 admin" if e["admin_only"] else ""
    note = f" ({e['notes'][:150]})" if e["notes"] else ""
    return f"`{e['name']}{' ' + params if params else ''}` — {e['description'] or '…'}{mark}{note}"


def build_help_pages(catalog):
    """Group the catalog by cog into embed-sized chunks. Returns a list of messages, each a list of discord.Embed
    that fits one Discord message (<= 10 embeds, <= MESSAGE_CHARS_MAX chars). Every command appears exactly once."""
    import discord  # local: keeps `find`/`render` users free of the embed code

    groups = {}
    for e in catalog:
        groups.setdefault(e["category"], []).append(e)
    embeds = [discord.Embed(title="🤖 BEANIE BOT - TRỢ GIÚP", description=HELP_INTRO, color=discord.Color.blue())]
    for cat in sorted(groups, key=lambda c: CATEGORY_TITLES.get(c, c)):
        title, chunk, size = CATEGORY_TITLES.get(cat, cat), [], 0
        parts = 0
        for line in [_help_line(e) for e in groups[cat]] + [None]:
            if chunk and (line is None or size + len(line) + 1 > EMBED_DESC_MAX):
                parts += 1
                embeds.append(discord.Embed(title=title + (f" ({parts})" if parts > 1 or line is not None else ""),
                                            description="\n".join(chunk), color=discord.Color.green()))
                chunk, size = [], 0
            if line is not None:
                chunk.append(line)
                size += len(line) + 1
    embeds[-1].set_footer(text="Gõ /help bất cứ lúc nào để xem lại danh sách này.")
    messages, cur, cur_size = [], [], 0
    for emb in embeds:
        n = len(emb.title or "") + len(emb.description or "") + len((emb.footer.text if emb.footer else "") or "")
        if cur and (len(cur) >= 10 or cur_size + n > MESSAGE_CHARS_MAX):
            messages.append(cur)
            cur, cur_size = [], 0
        cur.append(emb)
        cur_size += n
    return messages + [cur]


def _score(entry, qtokens, qnorm):
    name_tokens = set(_tokens(entry["name"]))
    kw_phrases = [_norm(k) for k in entry["keywords"]]
    kw_tokens = {t for k in entry["keywords"] for t in _tokens(k)}
    desc_tokens = set(_tokens(entry["description"]))
    param_tokens = {t for p in entry["params"] for t in _tokens(p["name"] + " " + p["description"])}
    score = 0.0
    for k in kw_phrases:  # a multi-word keyword found as a phrase in the query is the strongest signal
        if " " in k and k in qnorm:
            score += 6
    for t in qtokens:
        score += 5 if t in name_tokens else 0
        score += 3 if t in kw_tokens else 0
        score += 1 if t in desc_tokens else 0
        score += 0.5 if t in param_tokens else 0
    return score


def find_commands(catalog, query, limit=5):
    """Top matches for a task description or command name; an exact command name always comes first."""
    qnorm = _norm(query)
    bare = " ".join(re.findall(r"[a-z0-9_]+", qnorm))
    exact = [e for e in catalog if _norm(e["name"]).lstrip("/") == bare]
    qtokens = _tokens(query)
    scored = sorted(((_score(e, qtokens, qnorm), e) for e in catalog if e not in exact),
                    key=lambda x: (-x[0], x[1]["name"]))
    return (exact + [e for s, e in scored if s > 0])[:limit]


def render(entry):
    """Compact Vietnamese text for one command."""
    parts = []
    for p in entry["params"]:
        parts.append(f"{p['name']}:<{p['type']}>" if p["required"] else f"[{p['name']}:<{p['type']}>]")
    who = "chỉ admin (quyền Administrator)" if entry["admin_only"] else "mọi người"
    if entry["guild_only"]:
        who += ", chỉ dùng trong server"
    lines = [f"`{entry['name']}{' ' + ' '.join(parts) if parts else ''}` — {entry['description']}", f"Ai dùng: {who}"]
    for p in entry["params"]:
        extra = f" (chọn: {', '.join(p['choices'])})" if p["choices"] else ""
        lines.append(f"- {p['name']} ({'bắt buộc' if p['required'] else 'tuỳ chọn'}): {p['description']}{extra}")
    if entry["notes"]:
        lines.append(f"Lưu ý: {entry['notes']}")
    return "\n".join(lines)


def _join(entries, header=None, cap=MAX_CHARS):
    """Render entries until the cap; the rest are listed by name only."""
    text, rest = (header + "\n" if header else ""), []
    for i, e in enumerate(entries):
        block = render(e)
        if len(text) + len(block) + 2 > cap and i:
            rest = entries[i:]
            break
        text += block + "\n\n"
    if rest:
        text += "Còn có: " + ", ".join(e["name"] for e in rest)
    return text.strip()[:cap]


def answer_find(catalog, query):
    hits = find_commands(catalog, query, 5)
    if not hits:
        return "Không tìm thấy lệnh nào khớp. Đừng bịa lệnh; hãy chỉ người dùng gõ /help để xem danh sách lệnh."
    return _join(hits)


def answer_info(catalog, name):
    bare = " ".join(re.findall(r"[a-z0-9_]+", _norm(name)))
    hits = [e for e in catalog if _norm(e["name"]).lstrip("/") == bare]
    if not hits:  # group prefix, e.g. "rank" / "event" / "entry"
        hits = [e for e in catalog if _norm(e["name"]).lstrip("/").startswith(bare + " ")]
    if not hits:
        near = find_commands(catalog, name, 3)
        tip = " Gần giống: " + ", ".join(e["name"] for e in near) + "." if near else ""
        return f"Không có lệnh '{bare[:40]}'.{tip} Đừng bịa lệnh; người dùng có thể gõ /help."
    return _join(hits)
