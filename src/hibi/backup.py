"""正本のバックアップ（design.md §3・§12）。

追記だけの正本（タスク・カレンダー書き込み・不採用の記録）と、手で書いた設定を、日付つきの tar.gz に固める。
キャッシュ（hibi.db）は作り直せるので含めない。秘密情報（secrets/）は、バックアップ先に平文の写しを増やさないため含めない。
"""
from __future__ import annotations

import io
import os
import tarfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# バックアップするファイル（許可リスト）。無いものは飛ばす
CANONICAL_FILES = (
    "task-events.jsonl",
    "calendar-writes.jsonl",
    "plan-declined.jsonl",
    "recurring.toml",
    "alerts.toml",
    "accounts.toml",
    "places.toml",
    "ui-users",
    "health.jsonl",
    "notify-log.jsonl",
)
ARCHIVE_PREFIX = "hibi-backup-"
ARCHIVE_SUFFIX = ".tar.gz"
DEFAULT_KEEP = 30
MAX_STALE_HOURS = 36  # 点検で「古すぎる」とみなす経過時間（毎日 1 回の実行に余裕を見る）


class BackupError(Exception):
    pass


@dataclass(frozen=True)
class BackupResult:
    path: Path
    files: tuple[str, ...]
    pruned: int


def default_dest(home: Path) -> Path:
    return home / "backups"


def _list(dest: Path) -> list[Path]:
    if not dest.is_dir():
        return []
    return sorted(p for p in dest.iterdir() if p.name.startswith(ARCHIVE_PREFIX) and p.name.endswith(ARCHIVE_SUFFIX))


def list_backups(dest: Path) -> list[Path]:
    """古い順。"""
    return _list(dest)


def latest_age_hours(dest: Path, now: datetime) -> float | None:
    """最新のバックアップからの経過時間。無ければ None。"""
    backups = _list(dest)
    if not backups:
        return None
    return (now.timestamp() - backups[-1].stat().st_mtime) / 3600


def run_backup(home: Path, dest: Path, now: datetime, keep: int = DEFAULT_KEEP) -> BackupResult:
    """正本を固めて dest に置き、読み戻して確かめてから、古いものを keep 個になるまで消す。"""
    if keep < 1:
        raise BackupError("keep は 1 以上")
    present = [name for name in CANONICAL_FILES if (home / name).is_file()]
    if not present:
        raise BackupError("バックアップするファイルがありません")
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    final = dest / f"{ARCHIVE_PREFIX}{now:%Y%m%d-%H%M%S}{ARCHIVE_SUFFIX}"
    if final.exists():
        raise BackupError(f"同じ名前のバックアップがあります: {final.name}")
    tmp = final.with_name(final.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
            for name in present:
                data = (home / name).read_bytes()  # 追記中でも、読んだ時点の一貫した内容を入れる
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mtime = int(now.timestamp())
                info.mode = 0o600
                tar.addfile(info, io.BytesIO(data))
        verify(tmp, present)
        os.replace(tmp, final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    backups = _list(dest)
    stale = backups[: max(0, len(backups) - keep)]
    for old in stale:
        old.unlink()
    return BackupResult(path=final, files=tuple(present), pruned=len(stale))


def verify(archive: Path, expected: list[str]) -> None:
    """アーカイブを読み戻し、期待したファイルが入っていて中身が読めることを確かめる。"""
    try:
        with tarfile.open(archive, "r:gz") as tar:
            names = tar.getnames()
            for member in tar.getmembers():
                fh = tar.extractfile(member)
                if fh is None or len(fh.read()) != member.size:
                    raise BackupError(f"読み戻しに失敗: {member.name}")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise BackupError(f"アーカイブを読めません: {type(exc).__name__}") from exc
    if sorted(names) != sorted(expected):
        raise BackupError("アーカイブの中身が期待と違います")


def restore(archive: Path, to_dir: Path) -> list[str]:
    """アーカイブを空のディレクトリに展開する。~/.hibi には直接戻さない（確かめてから手で戻す）。"""
    if to_dir.exists() and any(to_dir.iterdir()):
        raise BackupError("展開先は空のディレクトリにしてください")
    to_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    restored = []
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            if member.name not in CANONICAL_FILES:  # 許可リストにない名前（../ など）は展開しない
                raise BackupError("想定外のファイルが入っています")
            fh = tar.extractfile(member)
            assert fh is not None
            target = to_dir / member.name
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(fh.read())
            restored.append(member.name)
    return restored
