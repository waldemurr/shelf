"""On-demand Postgres backup/restore ops CLI.

Usage:
  python -m app.scripts.backup                  # take a backup now
  python -m app.scripts.backup --list           # list existing backups
  python -m app.scripts.backup --prune          # apply the retention policy
  python -m app.scripts.backup --restore PATH   # restore a dump (asks first)
  python -m app.scripts.backup --restore PATH --yes
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path

from app.core.config import settings
from app.services.backup import (
    BackupError,
    list_backups,
    prune_backups,
    restore_backup,
    run_backup,
)


async def _cmd_backup() -> int:
    result = await run_backup()
    print(f"backup written: {result.path} ({result.size_bytes:,} bytes)")
    print(f"sha256: {result.sha256}")
    return 0


def _cmd_list() -> int:
    backups = list_backups()
    if not backups:
        print("no backups found")
        return 0
    for path in backups:
        stat = path.stat()
        mtime = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        print(f"{path.name}  {stat.st_size:>13,} bytes  mtime={mtime}")
    return 0


def _cmd_prune() -> int:
    removed = prune_backups()
    if not removed:
        print("nothing to prune")
        return 0
    for path in removed:
        print(f"removed: {path.name}")
    return 0


def _cmd_restore(path_str: str, assume_yes: bool) -> int:
    source = Path(path_str)
    if not assume_yes:
        # blocking input() — kept out of async context on purpose (ASYNC250)
        answer = input(f"Restore {source} into database '{settings.POSTGRES_DB}'? [y/N] ")
        if answer.strip().lower() not in {"y", "yes"}:
            print("aborted")
            return 1
    asyncio.run(restore_backup(source))
    print(f"restored: {source}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Postgres backup ops CLI")
    parser.add_argument("--list", action="store_true", help="list existing backups")
    parser.add_argument("--prune", action="store_true", help="apply the retention policy")
    parser.add_argument("--restore", metavar="PATH", help="restore a dump file")
    parser.add_argument("--yes", action="store_true", help="skip the restore confirmation")
    args = parser.parse_args()

    try:
        if args.restore:
            return _cmd_restore(args.restore, args.yes)
        if args.list:
            return _cmd_list()
        if args.prune:
            return _cmd_prune()
        return asyncio.run(_cmd_backup())
    except BackupError as e:
        print(f"backup error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())