"""Unit tests for the pg_dump backup service (no live DB needed).

pg_dump/pg_restore are faked at the subprocess boundary; retention, sidecar
writing, argv/env hygiene and error paths are covered against tmp_path.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.core.config import settings
from app.services import backup


@pytest.fixture(autouse=True)
def _fake_pg_tools(monkeypatch):
    """Pretend pg_dump/pg_restore exist on PATH."""
    monkeypatch.setattr(backup.shutil, "which", lambda tool: f"/usr/bin/{tool}")


@pytest.fixture
def backup_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BACKUP_DIR", str(tmp_path))
    return tmp_path


class _FakeProcess:
    def __init__(self, *, returncode=0, stderr=b"", write_to=None, content=b"dump", delay=0.0):
        self.returncode = returncode
        self._stderr = stderr
        self._write_to = write_to
        self._content = content
        self._delay = delay
        self.killed = False

    async def communicate(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._write_to is not None:
            self._write_to.write_bytes(self._content)
        return b"", self._stderr

    def kill(self):
        self.killed = True

    async def wait(self):
        return self.returncode


def _fake_subprocess(monkeypatch, *, returncode=0, stderr=b"", content=b"dump", delay=0.0):
    """Replace asyncio.create_subprocess_exec; captures cmd/env/proc."""
    captured: dict = {}

    async def factory(*cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["env"] = kwargs.get("env")
        dest = Path(cmd[cmd.index("--file") + 1]) if "--file" in cmd else None
        captured["proc"] = _FakeProcess(
            returncode=returncode, stderr=stderr, write_to=dest, content=content, delay=delay
        )
        return captured["proc"]

    monkeypatch.setattr(backup.asyncio, "create_subprocess_exec", factory)
    return captured


def test_backup_filename_format():
    name = backup.backup_filename(datetime(2026, 12, 10, 3, 4, 5, tzinfo=UTC))
    assert name == "shelfsense_20261210_030405.dump"


def test_build_dump_command_shape():
    cmd = backup.build_dump_command(Path("/backups/x.dump"))
    assert cmd[0] == "pg_dump"
    assert "--format=custom" in cmd
    assert "--file" in cmd and cmd[cmd.index("--file") + 1] == "/backups/x.dump"
    # the password must never appear in argv (world-readable via ps)
    assert settings.POSTGRES_PASSWORD not in " ".join(cmd)


def test_build_restore_command_shape():
    cmd = backup.build_restore_command(Path("/backups/x.dump"))
    assert cmd[0] == "pg_restore"
    assert "--clean" in cmd and "--if-exists" in cmd
    assert cmd[-1] == "/backups/x.dump"


def test_list_and_prune_backups(tmp_path):
    for i in range(5):
        (tmp_path / f"shelfsense_2026010{i}_000000.dump").write_bytes(b"x")
        (tmp_path / f"shelfsense_2026010{i}_000000.dump.sha256").write_text("h")
    (tmp_path / "not_a_dump.txt").write_bytes(b"x")

    assert len(backup.list_backups(tmp_path)) == 5

    removed = backup.prune_backups(keep=2, directory=tmp_path)
    assert [p.name for p in removed] == [
        "shelfsense_20260100_000000.dump",
        "shelfsense_20260101_000000.dump",
        "shelfsense_20260102_000000.dump",
    ]
    assert len(backup.list_backups(tmp_path)) == 2
    # sidecars go with their dump; unrelated files are untouched
    assert not (tmp_path / "shelfsense_20260100_000000.dump.sha256").exists()
    assert (tmp_path / "not_a_dump.txt").exists()


def test_list_backups_missing_dir(tmp_path):
    assert backup.list_backups(tmp_path / "nope") == []


async def test_run_backup_writes_dump_and_sidecar(backup_dir, monkeypatch):
    captured = _fake_subprocess(monkeypatch)
    result = await backup.run_backup()

    assert result.path.parent == backup_dir
    assert result.path.name.startswith("shelfsense_") and result.path.name.endswith(".dump")
    assert result.path.read_bytes() == b"dump"
    assert result.size_bytes == 4
    assert result.sha256 == hashlib.sha256(b"dump").hexdigest()

    sidecar = result.path.with_suffix(".dump.sha256")
    assert sidecar.read_text() == f"{result.sha256}  {result.path.name}\n"

    # password travels via env, never argv
    assert captured["env"]["PGPASSWORD"] == settings.POSTGRES_PASSWORD
    assert settings.POSTGRES_PASSWORD not in " ".join(captured["cmd"])


async def test_run_backup_prunes_old_dumps(backup_dir, monkeypatch):
    monkeypatch.setattr(settings, "BACKUP_RETENTION_COUNT", 2)
    for i in range(4):
        (backup_dir / f"shelfsense_2026010{i}_000000.dump").write_bytes(b"old")
    _fake_subprocess(monkeypatch)

    result = await backup.run_backup()
    dumps = backup.list_backups(backup_dir)
    assert len(dumps) == 2
    assert result.path in dumps


async def test_run_backup_failure_raises(backup_dir, monkeypatch):
    _fake_subprocess(monkeypatch, returncode=1, stderr=b"pg_dump: error: connection failed")
    with pytest.raises(backup.BackupError, match="connection failed"):
        await backup.run_backup()
    assert backup.list_backups(backup_dir) == []


async def test_run_backup_empty_output_raises(backup_dir, monkeypatch):
    _fake_subprocess(monkeypatch, content=b"")
    with pytest.raises(backup.BackupError, match="no output file"):
        await backup.run_backup()
    assert backup.list_backups(backup_dir) == []


async def test_run_backup_timeout_kills_process(backup_dir, monkeypatch):
    monkeypatch.setattr(settings, "BACKUP_TIMEOUT_SECONDS", 1)
    captured = _fake_subprocess(monkeypatch, delay=5)
    with pytest.raises(backup.BackupError, match="timed out"):
        await backup.run_backup()
    assert captured["proc"].killed


async def test_run_backup_missing_tool(backup_dir, monkeypatch):
    monkeypatch.setattr(backup.shutil, "which", lambda tool: None)
    with pytest.raises(backup.BackupError, match="pg_dump not found"):
        await backup.run_backup()


async def test_restore_backup_runs_pg_restore(backup_dir, monkeypatch):
    src = backup_dir / "shelfsense_20260101_000000.dump"
    src.write_bytes(b"dump")
    captured = _fake_subprocess(monkeypatch)

    await backup.restore_backup(src)
    assert captured["cmd"][0] == "pg_restore"
    assert "--clean" in captured["cmd"] and "--if-exists" in captured["cmd"]
    assert captured["cmd"][-1] == str(src)


async def test_restore_missing_file_raises(backup_dir):
    with pytest.raises(backup.BackupError, match="not found"):
        await backup.restore_backup(backup_dir / "nope.dump")