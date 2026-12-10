"""
RCON command policy for the Minecraft feature (open to every user, so destructive
commands are blocked). Pure functions; lists overridable via env MC_RCON_ALLOW / MC_RCON_DENY
(comma separated). Effective deny = DEFAULT_DENY | env deny; effective allow = (env allow or
DEFAULT_ALLOW) - DEFAULT_DENY, so env can never re-allow a default-denied command.
No '@' selector is accepted anywhere; tp/teleport only as `tp <name> <name>`.
"""

import re
from typing import Iterable, Optional, Tuple

MAX_CMD_LEN = 200

DEFAULT_ALLOW = frozenset({
    "list", "say", "tell", "msg", "w", "me", "time", "weather", "seed", "tp", "teleport",
    "give", "gamemode", "xp", "experience", "title", "difficulty", "save-all",
    "whitelist",  # only `whitelist list`, see _ARG_RULES
})

DEFAULT_DENY = frozenset({
    "op", "deop", "ban", "ban-ip", "pardon", "pardon-ip", "stop", "kick", "save-off",
    "debug", "reload", "function", "execute", "setworldspawn", "defaultgamemode", "gamerule",
    "publish", "perf", "jfr", "transfer", "fill", "setblock", "clone", "summon", "kill",
    "data", "datapack", "scoreboard", "team", "forceload", "tellraw", "worldborder",
    "setidletimeout", "spawnpoint",
})

# first token -> the only allowed argument list
_ARG_RULES = {"whitelist": ["list"]}

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NAME = re.compile(r"[A-Za-z0-9_]{1,16}")
_TP = {"tp", "teleport"}


def parse_list(raw: Optional[str]) -> Optional[frozenset]:
    """Parse comma separated env value; None/blank -> None (use defaults)."""
    if raw is None or not raw.strip():
        return None
    return frozenset(x.strip().lower().lstrip("/") for x in raw.split(",") if x.strip())


def normalize_command(cmd) -> Tuple[Optional[str], str]:
    """Return (normalized, error). normalized is None on error."""
    if not isinstance(cmd, str):
        return None, "Lệnh không hợp lệ."
    if _CONTROL.search(cmd):
        return None, "Lệnh chứa ký tự điều khiển/xuống dòng nên bị từ chối."
    out = " ".join(cmd.strip().lstrip("/").split())
    if not out:
        return None, "Lệnh trống."
    if len(out) > MAX_CMD_LEN:
        return None, f"Lệnh quá dài (tối đa {MAX_CMD_LEN} ký tự)."
    return out, ""


def check_rcon_command(
    cmd: str,
    allow: Optional[Iterable[str]] = None,
    deny: Optional[Iterable[str]] = None,
) -> Tuple[bool, str]:
    """(ok, reason). reason is Vietnamese when denied, '' when ok."""
    norm, err = normalize_command(cmd)
    if norm is None:
        return False, err
    if allow is None or deny is None:
        from core.config import BotConfig  # lazy: keep this module pure/testable
        if allow is None:
            allow = parse_list(getattr(BotConfig, "MC_RCON_ALLOW", None))
        if deny is None:
            deny = parse_list(getattr(BotConfig, "MC_RCON_DENY", None))
    allow = (DEFAULT_ALLOW if allow is None else frozenset(allow)) - DEFAULT_DENY
    deny = DEFAULT_DENY | (frozenset() if deny is None else frozenset(deny))

    parts = norm.split(" ")
    first = parts[0].lower()
    if first.startswith("minecraft:"):
        first = first[len("minecraft:"):]
    shown = re.sub(r"[^\w:.-]", "?", first)[:32]
    if "@" in norm:
        return False, "Lệnh có selector `@` bị chặn (chỉ dùng tên người chơi cụ thể)."
    if first in deny:
        return False, f"Lệnh `{shown}` bị chặn vì quá nguy hiểm."
    if first not in allow:
        return False, f"Lệnh `{shown}` không nằm trong danh sách được phép."
    if first in _TP and not (len(parts) == 3 and all(_NAME.fullmatch(p) for p in parts[1:])):
        return False, f"Lệnh `{first}` chỉ được phép dạng `{first} <tên> <tên>` (không tọa độ)."
    rule = _ARG_RULES.get(first)
    if rule is not None and [p.lower() for p in parts[1:]] != rule:
        return False, f"Lệnh `{first}` chỉ được phép dùng dạng `{first} {' '.join(rule)}`."
    return True, ""
