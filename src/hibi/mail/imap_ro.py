"""読み取り専用の IMAP 接続（design.md §5.1）。

hibi はメールサーバーに何も書かない。既読の印も付けない。そのために、
- フォルダは EXAMINE（読み取り専用）でだけ開く
- 本文・ヘッダは BODY.PEEK[...] でだけ取る（BODY[...] や RFC822 は \\Seen を付ける）
- STORE / EXPUNGE / COPY / MOVE / APPEND / DELETE など、書く命令を出すメソッドを持たない
とし、取り出す項目は許可リストで検査する。下書きの APPEND（段階 P3）は、別のクラスで明示的に扱う。
"""
from __future__ import annotations

import imaplib
import re
import ssl
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from hibi.mail.mutf7 import decode_mutf7

DEFAULT_TIMEOUT_SECONDS = 30
# 1 回の UID FETCH で指定する UID の上限（命令の行が長くなりすぎないように）
FETCH_CHUNK = 500
# 取り出してよい項目（\Seen を変えないもの）
ALLOWED_FETCH_ITEMS = frozenset(
    {"UID", "FLAGS", "INTERNALDATE", "RFC822.SIZE", "ENVELOPE", "BODYSTRUCTURE", "MODSEQ", "X-GM-THRID", "X-GM-LABELS"}
)
_FETCH_TOKEN_RE = re.compile(r"BODY\.PEEK\[[^\]]*\](?:<\d+(?:\.\d+)?>)?|[A-Z0-9][A-Z0-9.\-]*")
_LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.*)$')
_UID_RE = re.compile(rb"\bUID (\d+)")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# RFC 6154 の特別な用途の印
SPECIAL_USE_FLAGS = frozenset({"\\All", "\\Archive", "\\Drafts", "\\Flagged", "\\Junk", "\\Sent", "\\Trash"})


class ImapReadOnlyError(Exception):
    """読み取り専用の約束に反する要求（書く命令、\\Seen を付ける取り出し）。"""


class ImapError(Exception):
    """サーバーが NO / BAD を返した。"""


@dataclass(frozen=True)
class Folder:
    raw_name: str  # サーバーに送るときの名前（modified UTF-7 のまま）
    name: str  # 表示用に復号した名前
    flags: frozenset[str]

    @property
    def special_use(self) -> frozenset[str]:
        return self.flags & SPECIAL_USE_FLAGS

    @property
    def selectable(self) -> bool:
        lowered = {f.lower() for f in self.flags}
        return "\\noselect" not in lowered and "\\nonexistent" not in lowered


@dataclass(frozen=True)
class MailboxInfo:
    name: str
    exists: int
    uidvalidity: int | None


def validate_fetch_items(items: str) -> None:
    """取り出す項目が \\Seen を変えないものだけかを確かめる。違えば ImapReadOnlyError。"""
    spec = items.strip()
    if spec.startswith("(") and spec.endswith(")"):
        spec = spec[1:-1]
    upper = spec.upper()
    pos = 0
    found = False
    while pos < len(upper):
        if upper[pos].isspace():
            pos += 1
            continue
        match = _FETCH_TOKEN_RE.match(upper, pos)
        if not match:
            raise ImapReadOnlyError(f"取り出す項目を解釈できません: {items!r}")
        token = match.group(0)
        if not token.startswith("BODY.PEEK[") and token not in ALLOWED_FETCH_ITEMS:
            raise ImapReadOnlyError(f"{token} は取り出せません（本文は BODY.PEEK[...] を使う）")
        found = True
        pos = match.end()
    if not found:
        raise ImapReadOnlyError("取り出す項目が空です")


def quote_mailbox(name: str) -> str:
    """フォルダ名を IMAP の引用符つきの文字列にする。"""
    if any(c in name for c in "\r\n\0"):
        raise ValueError("フォルダ名に改行・NUL は使えません")
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(value: bytes) -> str:
    text = value.decode("utf-8", errors="replace").strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return re.sub(r"\\(.)", r"\1", text[1:-1])
    return text


def parse_list_line(item: bytes | tuple[bytes, bytes]) -> Folder | None:
    """LIST の応答 1 行を Folder にする。名前がリテラル（{n}）で届いたときは tuple になる。"""
    literal_name: bytes | None = None
    if isinstance(item, tuple):
        line, literal_name = item[0], item[1]
    else:
        line = item
    match = _LIST_RE.match(line)
    if not match:
        return None
    raw_name = literal_name.decode("utf-8", errors="replace") if literal_name is not None else _unquote(match.group("name"))
    flags = frozenset(match.group("flags").decode("ascii", errors="replace").split())
    return Folder(raw_name=raw_name, name=decode_mutf7(raw_name), flags=flags)


def imap_date(day: date) -> str:
    """SEARCH SINCE などに使う日付（ロケールに依らず英語の月名）。"""
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year:04d}"


def uid_ranges(uids: Iterable[int]) -> str:
    """UID の並びを `1:5,7,9:10` の形にする。"""
    values = sorted(set(uids))
    if not values:
        raise ValueError("UID が空です")
    parts: list[str] = []
    start = prev = values[0]
    for uid in values[1:]:
        if uid == prev + 1:
            prev = uid
            continue
        parts.append(f"{start}:{prev}" if start != prev else str(start))
        start = prev = uid
    parts.append(f"{start}:{prev}" if start != prev else str(start))
    return ",".join(parts)


def iter_fetch_items(data: Sequence[object]) -> Iterator[tuple[bytes, bytes | None]]:
    """UID FETCH の応答を (メタの行, リテラル) の組にする。リテラルが無い項目は None。"""
    for entry in data:
        if isinstance(entry, tuple) and len(entry) >= 2:
            yield entry[0], entry[1]
        elif isinstance(entry, bytes) and entry not in (b")",) and _UID_RE.search(entry):
            yield entry, None


def parse_uid(meta: bytes) -> int | None:
    match = _UID_RE.search(meta)
    return int(match.group(1)) if match else None


def parse_internaldate(meta: bytes) -> datetime | None:
    """INTERNALDATE をローカル時刻の datetime にする。"""
    parsed = imaplib.Internaldate2tuple(meta)
    if parsed is None:
        return None
    return datetime(*parsed[:6])


class ReadOnlyImap:
    """IMAP の読み取り専用の窓口。書く命令は持たない。"""

    def __init__(self, client: imaplib.IMAP4) -> None:
        self._client = client
        self._selected: str | None = None

    @classmethod
    def connect(cls, host: str, port: int, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> ReadOnlyImap:
        """TLS でつなぐ。証明書は必ず検証する（imaplib の既定は検証しないことがある）。"""
        context = ssl.create_default_context()
        client = imaplib.IMAP4_SSL(host, port, ssl_context=context, timeout=timeout)
        return cls(client)

    @staticmethod
    def _check(typ: str, data: object, what: str) -> None:
        if typ != "OK":
            raise ImapError(f"{what} が失敗しました: {typ}")

    def capabilities(self) -> frozenset[str]:
        typ, data = self._client.capability()
        self._check(typ, data, "CAPABILITY")
        words: list[str] = []
        for line in data:  # type: ignore[union-attr]
            if isinstance(line, bytes):
                words.extend(line.decode("ascii", errors="replace").split())
        return frozenset(w.upper() for w in words)

    def login(self, username: str, password: str) -> None:
        typ, data = self._client.login(username, password)
        self._check(typ, data, "LOGIN")

    def list_folders(self) -> list[Folder]:
        typ, data = self._client.list()
        self._check(typ, data, "LIST")
        folders = []
        for item in data:  # type: ignore[union-attr]
            if item is None:
                continue
            folder = parse_list_line(item)  # type: ignore[arg-type]
            if folder is not None:
                folders.append(folder)
        return folders

    def status_messages(self, raw_name: str) -> int | None:
        """フォルダの通数（STATUS は選択を変えず、印も変えない）。"""
        typ, data = self._client.status(quote_mailbox(raw_name), "(MESSAGES)")
        if typ != "OK":
            return None
        match = re.search(rb"MESSAGES (\d+)", b" ".join(d for d in data if isinstance(d, bytes)))  # type: ignore[union-attr]
        return int(match.group(1)) if match else None

    def examine(self, raw_name: str) -> MailboxInfo:
        """フォルダを読み取り専用で開く（imaplib の readonly=True は EXAMINE を送る）。"""
        typ, data = self._client.select(quote_mailbox(raw_name), readonly=True)
        self._check(typ, data, f"EXAMINE {raw_name}")
        self._selected = raw_name
        exists = int(data[0]) if data and data[0] else 0  # type: ignore[index]
        _, validity = self._client.response("UIDVALIDITY")
        uidvalidity = int(validity[0]) if validity and validity[0] else None
        return MailboxInfo(name=raw_name, exists=exists, uidvalidity=uidvalidity)

    def _require_selected(self) -> None:
        if self._selected is None:
            raise ImapReadOnlyError("先に examine() でフォルダを開いてください")

    def uid_search(self, *criteria: str) -> list[int]:
        self._require_selected()
        typ, data = self._client.uid("SEARCH", *criteria)
        self._check(typ, data, "UID SEARCH")
        uids: list[int] = []
        for line in data:  # type: ignore[union-attr]
            if isinstance(line, bytes):
                uids.extend(int(x) for x in line.split())
        return uids

    def uid_fetch(self, uids: Sequence[int], items: str) -> list[object]:
        """UID FETCH。項目は validate_fetch_items で検査し、FETCH_CHUNK 件ずつ取る。"""
        self._require_selected()
        validate_fetch_items(items)
        result: list[object] = []
        ordered = sorted(set(uids))
        for start in range(0, len(ordered), FETCH_CHUNK):
            chunk = ordered[start : start + FETCH_CHUNK]
            typ, data = self._client.uid("FETCH", uid_ranges(chunk), items)
            self._check(typ, data, "UID FETCH")
            result.extend(d for d in data if d is not None)  # type: ignore[union-attr]
        return result

    def logout(self) -> None:
        try:
            self._client.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
