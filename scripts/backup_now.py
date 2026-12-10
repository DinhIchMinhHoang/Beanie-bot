"""Run one backup now (for the deploy script). Exit 0 on success, 1 otherwise."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.backup import make_backup  # noqa: E402
from core.config import BotConfig  # noqa: E402
from core.object_store import get_object_store  # noqa: E402


async def main():
    store = get_object_store()
    if not store.configured:
        print("S3 not configured")
        return 1
    storage = BotConfig.get_storage()
    try:
        key = await make_backup(storage, store, keep=BotConfig.BACKUP_KEEP)
    finally:
        BotConfig.close_storage()
    print(f"backup {'ok: ' + key if key else 'FAILED'}")
    return 0 if key else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
