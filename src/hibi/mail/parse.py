"""メールの解析：ヘッダの要点、本文のテキスト化、会議の招待（design.md §5.1・§5.2）。

日本語のメールは ISO-2022-JP・Shift_JIS・壊れた MIME の見出しが混じる。読めない部分は置き換えて先へ進む。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from email import message_from_bytes, policy
from email.errors import HeaderParseError
from email.header import Header, decode_header
from email.message import Message
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from zoneinfo import ZoneInfo

from hibi.mail.headers import parse_headers

# 本文のテキストの上限（巨大なメールで DB を膨らませない）
MAX_BODY_CHARS = 200_000
DEFAULT_TIME_ZONE = ZoneInfo("Asia/Tokyo")
_MSGID_RE = re.compile(r"<[^<>\s]+>")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
# 日本語の古いメールで、宣言と違う文字コードのときに試す順
_FALLBACK_CHARSETS = ("utf-8", "iso-2022-jp", "cp932", "euc-jp")


def decode_bytes(data: bytes) -> str:
    """文字コードの分からないバイト列を、日本語のメールでよくある順に試して読む。"""
    for charset in _FALLBACK_CHARSETS:
        try:
            return data.decode(charset)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def decode_text(value: object) -> str:
    """MIME の見出し（=?...?=）や、符号化されていない 8 ビットのヘッダを読める文字列にする。壊れていれば元のまま。"""
    if value is None:
        return ""
    try:
        parts = decode_header(value if isinstance(value, Header) else str(value))
    except (HeaderParseError, ValueError):
        return str(value).strip()
    out: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, str):
            out.append(chunk)
            continue
        if charset in (None, "unknown-8bit"):
            # 生の 8 ビット（宣言なし）か、ASCII の部分
            out.append(decode_bytes(chunk))
            continue
        try:
            out.append(chunk.decode(charset))
        except (LookupError, UnicodeDecodeError):
            out.append(decode_bytes(chunk))
    # 符号化された語どうしの間の空白は decode_header が除くが、符号化されていない部分との境目は残す
    if len(parts) > 1 and any(cs for _, cs in parts):
        return _join_parts(parts, out).strip()
    return "".join(out).strip()


def _join_parts(parts: list[tuple[bytes | str, str | None]], decoded: list[str]) -> str:
    """make_header と同じく、符号化された部分とそうでない部分の間に空白を入れる。"""
    result = ""
    previous_encoded: bool | None = None
    for (_, charset), text in zip(parts, decoded):
        encoded = charset not in (None, "unknown-8bit")
        if result and previous_encoded is not None and encoded != previous_encoded and not result.endswith(" ") and not text.startswith(" "):
            result += " "
        result += text
        previous_encoded = encoded
    return result


def _addresses(msg: Message, name: str) -> list[str]:
    values = [str(v) for v in (msg.get_all(name) or [])]
    return [addr.strip().lower() for _, addr in getaddresses(values) if "@" in addr]


def message_ids(value: object) -> list[str]:
    return _MSGID_RE.findall(str(value or ""))


@dataclass(frozen=True)
class MessageMeta:
    """ヘッダの要点。"""

    message_id: str | None
    in_reply_to: list[str]
    refs: list[str]
    from_addr: str
    from_name: str
    to_addrs: list[str]
    cc_addrs: list[str]
    subject: str
    sent_at: datetime | None
    headers: Message = field(repr=False, compare=False)

    @property
    def thread_key(self) -> str | None:
        """スレッドの根（References の先頭、無ければ In-Reply-To、無ければ自分の Message-ID）。"""
        if self.refs:
            return self.refs[0]
        if self.in_reply_to:
            return self.in_reply_to[0]
        return self.message_id


def parse_meta(raw_header: bytes) -> MessageMeta:
    msg = parse_headers(raw_header)
    name, addr = parseaddr(decode_text(msg.get("From")))
    if not addr:
        _, addr = parseaddr(str(msg.get("From") or ""))
    ids = message_ids(msg.get("Message-ID"))
    sent_at: datetime | None
    try:
        sent_at = parsedate_to_datetime(str(msg.get("Date"))) if msg.get("Date") else None
        if sent_at is not None and sent_at.tzinfo is None:
            sent_at = sent_at.replace(tzinfo=DEFAULT_TIME_ZONE)
    except (TypeError, ValueError, IndexError):
        sent_at = None
    return MessageMeta(
        message_id=ids[0] if ids else None,
        in_reply_to=message_ids(msg.get("In-Reply-To")),
        refs=message_ids(msg.get("References")),
        from_addr=addr.strip().lower(),
        from_name=name.strip(),
        to_addrs=_addresses(msg, "To"),
        cc_addrs=_addresses(msg, "Cc"),
        subject=decode_text(msg.get("Subject")),
        sent_at=sent_at,
        headers=msg,
    )


class _HtmlToText(HTMLParser):
    """HTML を素朴にテキストにする（script・style は捨てる。段落と改行は残す）。"""

    _BLOCK = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "table"})
    _SKIP = frozenset({"script", "style", "head", "title"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _HtmlToText()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 壊れた HTML でも読めた分を返す
        pass
    lines = (line.strip() for line in "".join(parser.parts).splitlines())
    return _BLANK_LINES_RE.sub("\n\n", "\n".join(lines)).strip()


def _part_text(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    declared = part.get_content_charset()
    for charset in ((declared,) if declared else ()) + _FALLBACK_CHARSETS:
        try:
            return payload.decode(charset)
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("utf-8", errors="replace")


def _parse(raw: bytes) -> Message:
    return message_from_bytes(raw, policy=policy.compat32)


def body_to_text(raw: bytes) -> str:
    """本文をテキストにする。text/plain を優先し、無ければ text/html を変換する。添付は読まない。"""
    msg = _parse(raw)
    plain: list[str] = []
    html: list[str] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        if (part.get("Content-Disposition") or "").lower().startswith("attachment"):
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain":
            plain.append(_part_text(part))
        elif ctype == "text/html":
            html.append(_part_text(part))
    text = "\n\n".join(t for t in plain if t.strip()) or "\n\n".join(html_to_text(h) for h in html)
    text = text.replace("\r\n", "\n").strip()
    return text[:MAX_BODY_CHARS]


@dataclass(frozen=True)
class Bounce:
    """配送エラーの通知（multipart/report; report-type=delivery-status）の要点。"""

    original_message_id: str | None
    original_from: str
    original_subject: str
    final_recipient: str | None
    status: str | None
    diagnostic: str | None

    def to_row(self) -> dict[str, object]:
        return {
            "original_message_id": self.original_message_id,
            "original_from": self.original_from,
            "original_subject": self.original_subject,
            "final_recipient": self.final_recipient,
            "status": self.status,
            "diagnostic": self.diagnostic,
        }


_DSN_FIELD_RE = {
    key: re.compile(rf"^{key}:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
    for key in ("Final-Recipient", "Status", "Diagnostic-Code")
}


def is_dsn(headers: Message) -> bool:
    """ヘッダから、配送エラーの通知かどうか。"""
    ctype = (headers.get("Content-Type") or "").lower()
    return "multipart/report" in ctype and "delivery-status" in ctype


def parse_bounce(raw: bytes) -> Bounce | None:
    """配送エラーの通知から、届かなかった宛先・理由・元のメールのヘッダを読む。"""
    msg = _parse(raw)
    status_text = ""
    original: Message | None = None
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype == "message/delivery-status":
            status_text = part.as_string()
        elif ctype == "message/rfc822" and part.is_multipart():
            original = part.get_payload(0)  # type: ignore[assignment]
        elif ctype == "text/rfc822-headers":
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes):
                original = parse_headers(payload if payload.endswith(b"\n\n") else payload + b"\r\n\r\n")
    if not status_text and original is None:
        return None

    def field(key: str) -> str | None:
        found = _DSN_FIELD_RE[key].search(status_text)
        return found.group(1).strip() if found else None

    final = field("Final-Recipient")
    if final and ";" in final:
        final = final.split(";", 1)[1].strip()
    ids = message_ids(original.get("Message-ID")) if original is not None else []
    _, orig_from = parseaddr(decode_text(original.get("From"))) if original is not None else ("", "")
    return Bounce(
        original_message_id=ids[0] if ids else None,
        original_from=orig_from.strip().lower(),
        original_subject=decode_text(original.get("Subject")) if original is not None else "",
        final_recipient=final.lower() if final else None,
        status=field("Status"),
        diagnostic=field("Diagnostic-Code"),
    )


@dataclass(frozen=True)
class Invite:
    """メールに付いた会議の招待（VEVENT 1 つ）。"""

    method: str
    ical_uid: str | None
    sequence: int
    summary: str
    start: datetime
    end: datetime
    all_day: bool
    organizer: str | None
    location: str | None

    def to_row(self) -> dict[str, object]:
        return {
            "method": self.method,
            "ical_uid": self.ical_uid,
            "sequence": self.sequence,
            "summary": self.summary,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "all_day": int(self.all_day),
            "organizer": self.organizer,
            "location": self.location,
        }


def _as_datetime(value: date | datetime) -> tuple[datetime, bool]:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=DEFAULT_TIME_ZONE)), False
    return datetime.combine(value, time(0), tzinfo=DEFAULT_TIME_ZONE), True


def extract_invites(raw: bytes) -> list[Invite]:
    """text/calendar の部分から招待を読む（LLM を通さない）。読めないものは飛ばす。"""
    from icalendar import Calendar

    invites: list[Invite] = []
    for part in _parse(raw).walk():
        if part.get_content_type() != "text/calendar":
            continue
        data = part.get_payload(decode=True)
        if not isinstance(data, bytes):
            continue
        try:
            cal = Calendar.from_ical(data)
        except Exception:  # noqa: BLE001 壊れた iCalendar は飛ばす
            continue
        method = str(cal.get("METHOD") or part.get_param("method") or "").upper()
        for event in cal.walk("VEVENT"):
            try:
                start, all_day = _as_datetime(event.decoded("DTSTART"))
                if event.get("DTEND") is not None:
                    end, _ = _as_datetime(event.decoded("DTEND"))
                elif event.get("DURATION") is not None:
                    end = start + event.decoded("DURATION")
                else:
                    end = start + (timedelta(days=1) if all_day else timedelta(0))
            except (KeyError, ValueError, TypeError):
                continue
            organizer = str(event.get("ORGANIZER") or "") or None
            if organizer and organizer.lower().startswith("mailto:"):
                organizer = organizer[len("mailto:") :]
            invites.append(
                Invite(
                    method=method,
                    ical_uid=str(event.get("UID")) if event.get("UID") else None,
                    sequence=int(event.get("SEQUENCE") or 0),
                    summary=str(event.get("SUMMARY") or ""),
                    start=start,
                    end=end,
                    all_day=all_day,
                    organizer=organizer.lower() if organizer else None,
                    location=str(event.get("LOCATION")) if event.get("LOCATION") else None,
                )
            )
    return invites
