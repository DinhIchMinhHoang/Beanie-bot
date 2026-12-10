"""Logging: QueueHandler -> QueueListener (file I/O off the event loop), daily rotation (VN time),
size-capped log dir (FIFO), secret redaction, separate beanie.log / errors.log / audit.log."""

import atexit
import logging
import logging.handlers
import os
import queue
import re
import threading
from datetime import datetime, timedelta

import pytz

from core.audit import AUDIT_LOGGER
from core.storage import env_int

VN_TZ = pytz.timezone("Asia/Ho_Chi_Minh")
FORMAT = "%(asctime)s %(levelname)s %(message)s"
ACTIVE_LOGS = ("beanie.log", "errors.log", "audit.log", "voice_debug.log")
VOICE_LOGGERS = ("discord.voice_state", "discord.voice_client", "discord.gateway")  # gateway = voice ws + main ws
_VOICE_WS_HINTS = ("oice", "DAVE", "MLS", "ip discovery", "detected ip", "secret key", "encryption modes")
SECRET_ENV_NAMES = (
    "DISCORD_TOKEN", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "RCON_PASSWORD", "SSH_PASSWORD",
    "AZURE_CLIENT_SECRET", "S3_ACCESS_KEY", "S3_SECRET_KEY", "GARAGE_RPC_SECRET", "GARAGE_ADMIN_TOKEN",
)

_REDACT_PATTERNS = (
    (re.compile(r"\w{23,28}\.\w{6,7}\.[\w-]{27,}"), "***"),  # Discord bot token
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}"), "***"),  # OpenAI / OpenRouter (sk-or-...) keys
    (re.compile(r"(?i)(password|secret|token)(\s*=\s*)(\"[^\"]*\"|'[^']*'|[^\s\"',;&}]+)"), r"\1\2***"),  # value stops before JSON syntax
    (re.compile(r"(?i)\bBearer\s+[\w.~+/=-]+"), "Bearer ***"),
    # voice ws frames are dict reprs: 'token': '..', 'secret_key': [..], 'session_id': '..'
    (re.compile(r"""(?i)(['"](?:token|secret_key|session_id)['"]\s*:\s*)(\[[^\]]*\]|"[^"]*"|'[^']*')"""), r"\1'***'"),
)


class RedactFilter(logging.Filter):
    """Mask secrets in the final message of every record. Never drops records."""

    def __init__(self, secrets=()):
        super().__init__()
        self.secrets = sorted({s for s in secrets if s and len(s) >= 4}, key=len, reverse=True)

    def redact(self, text: str) -> str:
        for value in self.secrets:
            text = text.replace(value, "***")
        for pattern, repl in _REDACT_PATTERNS:
            text = pattern.sub(repl, text)
        return text

    def filter(self, record):
        try:
            record.msg = self.redact(record.getMessage())
            record.args = None
            if record.exc_text:
                record.exc_text = self.redact(record.exc_text)
        except Exception:
            pass
        return True


class _AuditOnly(logging.Filter):
    def __init__(self, want_audit: bool):
        super().__init__()
        self.want_audit = want_audit

    def filter(self, record):
        return (record.name == AUDIT_LOGGER) == self.want_audit


class _VoiceOnly(logging.Filter):
    """Only the voice loggers; on discord.gateway only voice/DAVE lines (the main gateway DEBUG carries event payloads)."""

    def filter(self, record):
        if record.name not in VOICE_LOGGERS:
            return False
        return (record.name != "discord.gateway" or record.levelno >= logging.INFO
                or any(h in record.getMessage() for h in _VOICE_WS_HINTS))


class DailyFileHandler(logging.handlers.TimedRotatingFileHandler):
    """Rotates at midnight Asia/Ho_Chi_Minh (host timezone independent); calls after_rollover hook."""

    after_rollover = None

    def __init__(self, filename, backup_count):
        # utc=True only disables the host-DST adjustment; the boundary and suffix come from VN time below.
        super().__init__(filename, when="midnight", backupCount=backup_count, encoding="utf-8", utc=True)

    def computeRollover(self, currentTime):
        now = datetime.fromtimestamp(currentTime, VN_TZ)
        nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return nxt.timestamp()

    def rotation_filename(self, default_name):
        day = datetime.fromtimestamp(self.rolloverAt - 1, VN_TZ)
        return f"{self.baseFilename}.{day:%Y-%m-%d}"

    def doRollover(self):
        super().doRollover()
        if self.after_rollover:
            try:
                self.after_rollover()
            except Exception:
                pass


def sweep_logs(log_dir: str, max_bytes: int) -> list:
    """Delete oldest rotated files (never the active ones) until total size <= max_bytes. Returns deleted names."""
    entries = []
    for name in os.listdir(log_dir):
        path = os.path.join(log_dir, name)
        if os.path.isfile(path):
            st = os.stat(path)
            entries.append((name, path, st.st_mtime, st.st_size))
    total = sum(e[3] for e in entries)
    deleted = []
    for name, path, _, size in sorted((e for e in entries if e[0] not in ACTIVE_LOGS), key=lambda e: e[2]):
        if total <= max_bytes:
            break
        try:
            os.remove(path)
        except OSError:
            continue
        total -= size
        deleted.append(name)
    return deleted


_state = {"listener": None, "handler": None, "level": None, "lock": threading.Lock(), "voice_loggers": []}


def _install(handlers):
    """Route root + audit logger through one queue to `handlers` on a listener thread. Idempotent."""
    with _state["lock"]:
        if _state["listener"] is not None:
            return
        q = queue.Queue(-1)
        qh = logging.handlers.QueueHandler(q)
        listener = logging.handlers.QueueListener(q, *handlers, respect_handler_level=True)
        root = logging.getLogger()
        _state["level"] = root.level
        root.setLevel(logging.INFO)
        root.addHandler(qh)
        audit_logger = logging.getLogger(AUDIT_LOGGER)
        audit_logger.setLevel(logging.INFO)
        audit_logger.propagate = False
        audit_logger.addHandler(qh)
        listener.start()
        _state.update(listener=listener, handler=qh)


def setup_logging(base_dir: str, secrets=None, console=True):
    """Configure logging under <base_dir>/data/logs. Returns the log dir."""
    log_dir = os.path.join(base_dir, "data", "logs")
    os.makedirs(log_dir, exist_ok=True)
    days = max(env_int("LOG_RETENTION_DAYS", 14), 1)
    audit_days = max(env_int("AUDIT_RETENTION_DAYS", 90), 1)
    max_bytes = env_int("LOG_MAX_MB", 200) * 1024 * 1024
    if secrets is None:
        secrets = [os.getenv(n) for n in SECRET_ENV_NAMES]
    redact = RedactFilter(secrets)
    formatter = logging.Formatter(FORMAT)
    formatter.converter = lambda ts: datetime.fromtimestamp(ts, VN_TZ).timetuple()

    def sweep():
        sweep_logs(log_dir, max_bytes)

    handlers = []
    for name, level, keep, only_audit in (
        ("beanie.log", logging.INFO, days, False),
        ("errors.log", logging.WARNING, max(2 * days, 30), False),
        ("audit.log", logging.INFO, audit_days, True),
    ):
        h = DailyFileHandler(os.path.join(log_dir, name), keep)
        h.setLevel(level)
        h.setFormatter(logging.Formatter("%(message)s") if only_audit else formatter)
        h.addFilter(_AuditOnly(only_audit))
        h.addFilter(redact)
        h.after_rollover = sweep
        handlers.append(h)
    if env_int("VOICE_DEBUG", 1):  # DEBUG for the voice loggers, written ONLY to voice_debug.log
        vf = _VoiceOnly()
        h = DailyFileHandler(os.path.join(log_dir, "voice_debug.log"), days)
        h.setLevel(logging.DEBUG)
        h.setFormatter(formatter)
        h.addFilter(vf)
        h.addFilter(redact)
        h.after_rollover = sweep
        handlers.append(h)
        for name in VOICE_LOGGERS:
            lg = logging.getLogger(name)
            lg.setLevel(logging.DEBUG)
            lg.addFilter(vf)  # drop unwanted records before they reach the queue
            _state["voice_loggers"].append((lg, vf))
    if console:
        sh =logging.StreamHandler()
        sh.setLevel(logging.INFO)
        sh.setFormatter(formatter)
        sh.addFilter(_AuditOnly(False))
        sh.addFilter(redact)
        handlers.append(sh)
    sweep()
    _install(handlers)
    atexit.register(shutdown_logging)
    return log_dir


def shutdown_logging():
    """Flush the queue, stop the listener, close handlers. Safe to call twice."""
    with _state["lock"]:
        listener, qh = _state["listener"], _state["handler"]
        if listener is None:
            return
        _state["listener"] = _state["handler"] = None
        logging.getLogger().removeHandler(qh)
        logging.getLogger(AUDIT_LOGGER).removeHandler(qh)
        if _state["level"] is not None:
            logging.getLogger().setLevel(_state["level"])
        for lg, vf in _state["voice_loggers"]:
            lg.removeFilter(vf)
            lg.setLevel(logging.NOTSET)
        _state["voice_loggers"] = []
        listener.stop()  # drains remaining records
        for h in listener.handlers:
            h.close()
