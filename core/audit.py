"""Audit trail: one JSON line per sensitive action, written to data/logs/audit.log.

The 'beanie.audit' logger is wired to the log queue by core.logging_setup.setup_logging.
"""

import json
import logging
from datetime import datetime

import pytz

AUDIT_LOGGER = "beanie.audit"
MAX_VALUE_CHARS = 300
_VN = pytz.timezone("Asia/Ho_Chi_Minh")


def audit(event: str, **fields) -> None:
    """Write one audit line {ts, event, **fields}. Values are stringified and truncated. Never raises."""
    try:
        rec = {"ts": datetime.now(_VN).isoformat(timespec="seconds"), "event": str(event)[:MAX_VALUE_CHARS]}
        for key, value in fields.items():
            rec[str(key)] = str(value)[:MAX_VALUE_CHARS]
        logging.getLogger(AUDIT_LOGGER).info(json.dumps(rec, ensure_ascii=False))
    except Exception:
        pass
