"""Restore a SQLite backup from the bucket.

Usage: python scripts/restore_db.py <key|latest> --dest <path> [--force]
Downloads, gunzips, runs PRAGMA integrity_check; refuses to overwrite an existing DB without --force.
Stop the bot before restoring over the live DB.
"""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.backup import restore  # noqa: E402
from core.object_store import get_object_store  # noqa: E402


async def main(argv=None, store=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("key", help="backup key (backups/beanie-...sqlite3.gz) or 'latest'")
    ap.add_argument("--dest", required=True)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    store = store or get_object_store()
    if not store.configured:
        print("S3 not configured")
        return 1
    try:
        key = await restore(store, args.key, args.dest, args.force)
    except (FileExistsError, FileNotFoundError, ValueError) as e:
        print(f"restore failed: {e}")
        return 1
    print(f"restored {key} -> {args.dest} (integrity ok)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
