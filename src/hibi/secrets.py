"""秘密情報（パスワード）の保存と読み出し。

サーバーは SSH から使うことが多く、SSH のセッションや launchd のジョブからはログインの Keychain を読めないことがある。
kioku のトークン（`~/.kioku/token`）と同じく、本人だけが読めるファイル（ディレクトリ 0700、ファイル 0600）に置く（design.md §11）。
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

SECRETS_DIR_NAME = "secrets"
SECRET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
DIR_MODE = 0o700
FILE_MODE = 0o600
# 本人以外の権限ビット（グループ・その他）
_OTHERS_MASK = stat.S_IRWXG | stat.S_IRWXO


class SecretError(Exception):
    """秘密情報が無い・権限が緩い・名前が不正。"""


def _check_name(name: str) -> None:
    if not SECRET_NAME_RE.match(name):
        raise SecretError(f"秘密情報の名前 {name!r} が不正です（英小文字・数字・`-`・`_`）")


def secrets_dir(home: Path) -> Path:
    return home / SECRETS_DIR_NAME


def secret_path(home: Path, name: str) -> Path:
    _check_name(name)
    return secrets_dir(home) / name


def write_secret(home: Path, name: str, value: str) -> Path:
    """秘密情報を書く。途中で落ちても中途半端なファイルを残さないよう、一時ファイルから置き換える。"""
    if not value:
        raise SecretError("空の値は保存しません")
    path = secret_path(home, name)
    directory = path.parent
    directory.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    os.chmod(directory, DIR_MODE)
    tmp = directory / f".{name}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value)
        os.chmod(tmp, FILE_MODE)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def read_secret(home: Path, name: str) -> str:
    """秘密情報を読む。本人以外が読める権限なら、読まずに断る。"""
    path = secret_path(home, name)
    if not path.exists():
        raise SecretError(f"秘密情報 {name!r} がありません（`hibi secret set {name}` で登録してください）")
    for target in (path.parent, path):
        if target.stat().st_mode & _OTHERS_MASK:
            raise SecretError(f"{target} の権限が緩すぎます（ディレクトリは 700、ファイルは 600 にしてください）")
    value = path.read_text(encoding="utf-8").rstrip("\r\n")
    if not value:
        raise SecretError(f"秘密情報 {name!r} が空です")
    return value
