"""Docker healthcheck: healthy iff <base>/data/.heartbeat was touched < 120 s ago.

The bot rewrites that file every 30 s once it is connected and storage is open
(main.py heartbeat_loop). Base dir = BEANIE_BASE_DIR, default /app. Exit 0 = healthy, 1 = not.
"""
import os
import sys
import time

MAX_AGE = 120


def heartbeat_path():
    return os.path.join(os.getenv("BEANIE_BASE_DIR") or "/app", "data", ".heartbeat")


def is_healthy(path=None, now=None):
    try:
        mtime = os.stat(path or heartbeat_path()).st_mtime
    except OSError:
        return False
    return (time.time() if now is None else now) - mtime < MAX_AGE


if __name__ == "__main__":
    sys.exit(0 if is_healthy() else 1)
