"""Postgres backup service: pg_dump/pg_restore wrapper with retention.

Backups are custom-format dumps (``pg_dump -Fc``, compressed) written to
``settings.BACKUP_DIR`` with a ``.sha256`` sidecar. The scheduled path is the
arq cron job ``job_backup`` (see app.workers.settings); the on-demand path is
``python -m app.scripts.backup``. Restore is CLI-only on purpose — a scheduled
restore would be a foot-gun.

pg_dump/pg_restore must be >= the server major version (postgres 18 in
compose); the backend image installs them from the PGDG repo.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import settings

logger = logging.getLogger(__name__)

DUMP_SUFFIX = ".dump"
SIDECAR_SUFFIX = ".sha256"


class BackupError(RuntimeError):
    """pg_dump/pg_restore failed, timed out, or the tooling is missing."""


@dataclass(frozen=True)
class BackupResult:
    path: Path
    size_bytes: int
    sha256: str


def _pg_env() -> dict[str, str]:
    # Password travels via PGPASSWORD, never argv (argv is world-readable in ps).
    env = os.environ.copy()
    env["PGPASSWORD"] = settings.POSTGRES_PASSWORD
    return env


def _require_tool(tool: str) -> None:
    if shutil.which(tool) is None:
        raise BackupError(
            f"{tool} not found on PATH — install postgresql-client (>= the server "
            "major version, 18 here) or run inside the backend image"
        )


def backup_dir() -> Path:
    return Path(settings.BACKUP_DIR)


def backup_filename(now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return f"shelfsense_{now:%Y%m%d_%H%M%S}{DUMP_SUFFIX}"


def build_dump_command(dest: Path) -> list[str]:
    return [
        "pg_dump",
        "--host",
        settings.POSTGRES_HOST,
        "--port",
        str(settings.POSTGRES_PORT),
        "--username",
        settings.POSTGRES_USER,
        "--dbname",
        settings.POSTGRES_DB,
        "--format=custom",
        "--compress=6",
        "--no-password",
        "--file",
        str(dest),
    ]


def build_restore_command(source: Path) -> list[str]:
    return [
        "pg_restore",
        "--host",
        settings.POSTGRES_HOST,
        "--port",
        str(settings.POSTGRES_PORT),
        "--username",
        settings.POSTGRES_USER,
        "--dbname",
        settings.POSTGRES_DB,
        "--clean",
        "--if-exists",
        "--no-owner",
        "--no-privileges",
        str(source),
    ]


def list_backups(directory: Path | None = None) -> list[Path]:
    d = directory or backup_dir()
    if not d.is_dir():
        return []
    return sorted(d.glob(f"*{DUMP_SUFFIX}"))


def prune_backups(keep: int | None = None, directory: Path | None = None) -> list[Path]:
    """Delete all but the newest `keep` dumps (names are timestamp-sorted)."""
    keep = settings.BACKUP_RETENTION_COUNT if keep is None else keep
    dumps = list_backups(directory)
    removed: list[Path] = []
    for old in dumps[: max(0, len(dumps) - keep)]:
        old.unlink(missing_ok=True)
        old.with_suffix(old.suffix + SIDECAR_SUFFIX).unlink(missing_ok=True)
        removed.append(old)
    return removed


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


async def _run(cmd: list[str], timeout_s: int) -> None:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_pg_env(),
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise BackupError(f"{cmd[0]} timed out after {timeout_s}s") from None
    if proc.returncode != 0:
        detail = stderr.decode(errors="replace")[-2000:]
        raise BackupError(f"{cmd[0]} failed (exit {proc.returncode}): {detail}")


async def run_backup(directory: Path | None = None) -> BackupResult:
    """Take one compressed dump, write its sha256 sidecar, apply retention."""
    d = directory or backup_dir()
    d.mkdir(parents=True, exist_ok=True)
    _require_tool("pg_dump")
    dest = d / backup_filename()
    try:
        await _run(build_dump_command(dest), settings.BACKUP_TIMEOUT_SECONDS)
    except BackupError:
        # never leave a partial/failed dump behind for retention to count
        dest.unlink(missing_ok=True)
        raise
    if not dest.is_file() or dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        raise BackupError("pg_dump produced no output file")
    digest = _sha256(dest)
    dest.with_suffix(dest.suffix + SIDECAR_SUFFIX).write_text(
        f"{digest}  {dest.name}\n", encoding="utf-8"
    )
    removed = prune_backups(directory=d)
    result = BackupResult(path=dest, size_bytes=dest.stat().st_size, sha256=digest)
    logger.info(
        "backup ok path=%s size=%d sha256=%s pruned=%d",
        dest,
        result.size_bytes,
        digest,
        len(removed),
    )
    return result


async def restore_backup(source: Path) -> None:
    """Restore a dump with pg_restore --clean --if-exists (CLI-only path)."""
    _require_tool("pg_restore")
    if not source.is_file():  # noqa: ASYNC240
        raise BackupError(f"backup file not found: {source}")
    await _run(build_restore_command(source), settings.BACKUP_TIMEOUT_SECONDS)
    logger.info("restore ok source=%s", source)