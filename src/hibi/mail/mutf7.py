"""IMAP のフォルダ名の符号化（modified UTF-7、RFC 3501 §5.1.3）の復号。

日本語のフォルダ名（「送信済み」など）は `&MAFP4TBZMH8w3w-` のような形で届く。表示にだけ使い、
サーバーに送るフォルダ名は LIST で受け取った元の形のまま使う。
"""
from __future__ import annotations

import base64
import re

_SHIFTED_RE = re.compile(r"&([^-]*)-")


def _decode_shifted(match: re.Match[str]) -> str:
    body = match.group(1)
    if body == "":
        return "&"  # "&-" は "&" そのもの
    # modified base64：'/' の代わりに ',' を使い、末尾の '=' を省く
    b64 = body.replace(",", "/")
    b64 += "=" * (-len(b64) % 4)
    try:
        return base64.b64decode(b64, validate=True).decode("utf-16-be")
    except (ValueError, UnicodeDecodeError):
        return match.group(0)  # 壊れた符号はそのまま見せる


def decode_mutf7(name: str) -> str:
    """modified UTF-7 のフォルダ名を普通の文字列にする。"""
    return _SHIFTED_RE.sub(_decode_shifted, name)
