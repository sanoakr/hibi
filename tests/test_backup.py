"""正本のバックアップの試験（合成データのみ）。"""
from __future__ import annotations

import os
import stat
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hibi import backup
from hibi.config import AppConfig, ConfigError, parse_config
from hibi.health import check_backup

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 23, 6, 5, tzinfo=JST)


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / "secrets").mkdir(parents=True)
    (home / "secrets" / "imap-x").write_text("secret-value")
    (home / "task-events.jsonl").write_text('{"a":1}\n')
    (home / "calendar-writes.jsonl").write_text('{"b":2}\n')
    (home / "hibi.db").write_bytes(b"cache")
    return home


def test_backup_contains_only_allowlisted_files_with_private_mode(tmp_path: Path) -> None:
    home = _home(tmp_path)
    result = backup.run_backup(home, tmp_path / "dest", NOW)
    assert set(result.files) == {"task-events.jsonl", "calendar-writes.jsonl"}  # キャッシュと秘密は入らない
    with tarfile.open(result.path) as tar:
        assert sorted(tar.getnames()) == ["calendar-writes.jsonl", "task-events.jsonl"]
    assert stat.S_IMODE(os.stat(result.path).st_mode) == 0o600
    assert not list((tmp_path / "dest").glob("*.tmp"))


def test_prunes_old_backups_and_refuses_empty(tmp_path: Path) -> None:
    home = _home(tmp_path)
    dest = tmp_path / "dest"
    for day in range(5):
        backup.run_backup(home, dest, NOW + timedelta(days=day), keep=3)
    assert len(backup.list_backups(dest)) == 3
    assert backup.list_backups(dest)[0].name.startswith("hibi-backup-20261125")  # 古いものから消える
    with pytest.raises(backup.BackupError):
        backup.run_backup(tmp_path / "empty", dest, NOW)
    with pytest.raises(backup.BackupError):
        backup.run_backup(home, dest, NOW, keep=0)


def test_restore_roundtrip_and_safety(tmp_path: Path) -> None:
    home = _home(tmp_path)
    result = backup.run_backup(home, tmp_path / "dest", NOW)
    out = tmp_path / "restored"
    backup.restore(result.path, out)
    assert (out / "task-events.jsonl").read_text() == '{"a":1}\n'
    with pytest.raises(backup.BackupError):
        backup.restore(result.path, out)  # 空でない展開先には展開しない
    evil = tmp_path / "evil.tar.gz"
    import io

    with tarfile.open(evil, "w:gz") as tar:
        info = tarfile.TarInfo("../escape")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(backup.BackupError):
        backup.restore(evil, tmp_path / "r2")
    assert not (tmp_path / "escape").exists()


def test_health_check_flags_missing_and_stale(tmp_path: Path) -> None:
    home = _home(tmp_path)
    cfg = AppConfig()
    assert not check_backup(cfg, home).ok  # まだ無い
    result = backup.run_backup(home, backup.default_dest(home), datetime.now().astimezone())
    assert check_backup(cfg, home).ok
    old = datetime.now().timestamp() - 60 * 3600
    os.utime(result.path, (old, old))
    assert not check_backup(cfg, home).ok  # 止まっている


def test_backup_config() -> None:
    assert parse_config({}).backup.dest is None and parse_config({}).backup.keep == 30
    cfg = parse_config({"backup": {"dest": "~/Backups/hibi", "keep": 7}}).backup
    assert cfg.dest == "~/Backups/hibi" and cfg.keep == 7
    for bad in ({"dest": "relative/path"}, {"keep": 0}, {"keep": True}):
        with pytest.raises(ConfigError):
            parse_config({"backup": bad})
