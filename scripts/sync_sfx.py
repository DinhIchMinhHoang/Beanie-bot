"""Idempotent SFX sync between data/sfx/<guild>/custom_* and the bucket.

Usage: python scripts/sync_sfx.py [--pull]
Default pushes local files missing (or of different size) in the bucket; --pull downloads the reverse.
"""
import argparse
import asyncio
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.guild_config import GuildConfig  # noqa: E402
from core.object_store import get_object_store  # noqa: E402
from core.storage import resolve_base_dir  # noqa: E402

KEY_RE = re.compile(r"^sfx/(\d+)/(custom_\d+\.(?:mp3|ogg))$")


async def push(store, sfx_root):
    up = skipped = failed = 0
    for path in sorted(glob.glob(os.path.join(sfx_root, "*", "custom_*"))):
        name, guild = os.path.basename(path), os.path.basename(os.path.dirname(path))
        if not guild.isdigit() or not re.fullmatch(r"custom_\d+\.(mp3|ogg)", name):
            continue
        key = f"sfx/{guild}/{name}"
        if await store.stat(key) == os.path.getsize(path):
            skipped += 1
        elif await store.put_file(key, path):
            up += 1
        else:
            failed += 1
    return up, skipped, failed


async def pull(store, sfx_root):
    down = skipped = failed = 0
    for key in await store.list("sfx/"):
        m = KEY_RE.match(key)
        if not m:
            continue
        dest = os.path.join(sfx_root, m.group(1), m.group(2))
        size = await store.stat(key)
        if size is not None and os.path.exists(dest) and os.path.getsize(dest) == size:
            skipped += 1
        elif await store.get_file(key, dest):
            down += 1
        else:
            failed += 1
    return down, skipped, failed


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pull", action="store_true", help="download bucket -> local instead of push")
    args = ap.parse_args()
    store = get_object_store()
    if not store.configured:
        print("S3 not configured")
        return 1
    root = os.path.join(resolve_base_dir(), GuildConfig.SFX_DIR)
    done, skipped, failed = await (pull if args.pull else push)(store, root)
    print(f"{'downloaded' if args.pull else 'uploaded'}={done} skipped={skipped} failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
