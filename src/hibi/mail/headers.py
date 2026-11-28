"""ヘッダの実態調査（段階 P0、design.md §5.1.1）。

迷惑メールの判定に使えるヘッダ（サーバーの迷惑判定、送信元の認証、一斉送信の印）が、どのくらい付いているかを数える。
結果は件数だけで、件名・アドレス・本文は持たない（調査の出力は会話ログ経由で kioku に残るため）。
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import Message
from email.parser import BytesHeaderParser
from email.policy import compat32
from email.utils import getaddresses, parseaddr

# 迷惑判定・ウイルス検査を思わせる独自ヘッダの名前（値ではなく名前を集める）
SPAM_HEADER_NAME_RE = re.compile(r"^x-(?:.*spam.*|.*virus.*|rspamd.*|spamd.*|.*-av-.*|.*scanned.*)$", re.IGNORECASE)
# 有無を数えるヘッダ
TRACKED_HEADERS = (
    "authentication-results",
    "arc-authentication-results",
    "received-spf",
    "dkim-signature",
    "list-id",
    "list-unsubscribe",
    "precedence",
    "auto-submitted",
    "x-hibi-briefing",
)
_AUTH_RESULT_RE = re.compile(r"\b(spf|dkim|dmarc|arc)\s*=\s*([a-z]+)", re.IGNORECASE)
_SCORE_RE = re.compile(r"(?:score|hits)\s*=\s*(-?\d+(?:\.\d+)?)", re.IGNORECASE)
_RSPAMD_SCORE_RE = re.compile(r"\[\s*(-?\d+(?:\.\d+)?)\s*/")
_ENCODED_WORD_RE = re.compile(r"=\?([^?\s]+)\?([bqBQ])\?")
# 迷惑度の点数の区切り（SpamAssassin の既定の閾値 5.0 を挟む）
SCORE_BUCKETS = ((float("-inf"), 0.0, "<0"), (0.0, 2.0, "0-2"), (2.0, 5.0, "2-5"), (5.0, 10.0, "5-10"), (10.0, float("inf"), ">=10"))
BULK_PRECEDENCE = frozenset({"bulk", "list", "junk"})
# 組織の関門（Kaspersky Linux Mail Security）と Microsoft 365 の判定。値のうち決まった形の部分だけを数える
_KLMS_STATUS_RE = re.compile(r"^\s*([A-Za-z][A-Za-z ]{0,29})")
_MS_SCL_RE = re.compile(r"\bSCL:(-?\d+)", re.IGNORECASE)
_MS_BCL_RE = re.compile(r"\bBCL:(\d+)", re.IGNORECASE)
# Authentication-Results の先頭（判定したサーバーの名前）。ホスト名の形のものだけ数える
_AUTHSERV_ID_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9.-]{0,252})\s*(?:;|$)")
# 件名の先頭に付く迷惑メールの印（関門が付けるもの）。件名そのものは保存しない
# 判定サーバーの名前は、この通数以上に現れたものだけ名前で出す（やり取りのある他組織の名前を出さないため）
AUTHSERV_MIN_COUNT = 10
_SUBJECT_SPAM_TAG_RE = re.compile(r"^\s*[\[【(（]\s*(?:spam|suspected spam|meiwaku|迷惑|SPAM\?)", re.IGNORECASE)


def _bucket(score: float) -> str:
    for low, high, label in SCORE_BUCKETS:
        if low <= score < high:
            return label
    return "?"


def parse_headers(raw: bytes) -> Message:
    """ヘッダだけを読む。壊れたヘッダでも例外にしない（compat32）。"""
    return BytesHeaderParser(policy=compat32).parsebytes(raw)


def subject_encoding(msg: Message) -> str:
    """件名の符号化の種類（中身は見ない）。"""
    raw = msg.get("Subject")
    if raw is None:
        return "none"
    text = str(raw)
    charsets = {m.group(1).lower() for m in _ENCODED_WORD_RE.finditer(text)}
    if charsets:
        return "+".join(sorted(charsets))
    if any(ord(ch) > 127 for ch in text):
        return "raw-8bit"
    return "ascii"


def is_bulk(msg: Message) -> bool:
    """一斉送信・自動送信の印があるか（design.md §5.1 の仕分け）。"""
    if msg.get("List-Id") or msg.get("List-Unsubscribe"):
        return True
    precedence = (msg.get("Precedence") or "").strip().lower()
    if precedence in BULK_PRECEDENCE:
        return True
    auto = (msg.get("Auto-Submitted") or "").strip().lower()
    return bool(auto) and auto != "no"


def spam_score(msg: Message) -> float | None:
    """サーバーが付けた迷惑度の点数（SpamAssassin・rspamd の代表的な形）。無ければ None。"""
    for name in ("X-Spam-Score", "X-Spamd-Score", "X-Rspamd-Score"):
        value = msg.get(name)
        if value:
            try:
                return float(str(value).strip().split()[0])
            except (ValueError, IndexError):
                pass
    status = msg.get("X-Spam-Status")
    if status:
        match = _SCORE_RE.search(str(status))
        if match:
            return float(match.group(1))
    result = msg.get("X-Spamd-Result")
    if result:
        match = _RSPAMD_SCORE_RE.search(str(result))
        if match:
            return float(match.group(1))
    return None


@dataclass
class HeaderSurvey:
    """ヘッダの集計。件数だけを持つ。"""

    total: int = 0
    present: Counter[str] = field(default_factory=Counter)
    spam_header_names: Counter[str] = field(default_factory=Counter)
    spam_flag: Counter[str] = field(default_factory=Counter)
    spam_status: Counter[str] = field(default_factory=Counter)
    score_buckets: Counter[str] = field(default_factory=Counter)
    auth_results: Counter[str] = field(default_factory=Counter)
    subject_encodings: Counter[str] = field(default_factory=Counter)
    bulk: int = 0
    klms_status: Counter[str] = field(default_factory=Counter)
    ms_scl: Counter[str] = field(default_factory=Counter)
    ms_bcl: Counter[str] = field(default_factory=Counter)
    authserv_ids: Counter[str] = field(default_factory=Counter)
    subject_spam_tag: int = 0

    def add(self, msg: Message) -> None:
        self.total += 1
        names = {k.lower() for k in msg.keys()}
        for name in TRACKED_HEADERS:
            if name in names:
                self.present[name] += 1
        for name in names:
            if SPAM_HEADER_NAME_RE.match(name):
                self.spam_header_names[name] += 1
        flag = msg.get("X-Spam-Flag")
        if flag:
            self.spam_flag[str(flag).strip().upper()] += 1
        status = msg.get("X-Spam-Status")
        if status:
            first = str(status).strip().split(",")[0].split()[0] if str(status).strip() else ""
            self.spam_status[first.capitalize() or "?"] += 1
        score = spam_score(msg)
        if score is not None:
            self.score_buckets[_bucket(score)] += 1
        seen: set[str] = set()
        for header in msg.get_all("Authentication-Results") or []:
            for method, result in _AUTH_RESULT_RE.findall(str(header)):
                seen.add(f"{method.lower()}={result.lower()}")
        for item in seen:
            self.auth_results[item] += 1
        self.subject_encodings[subject_encoding(msg)] += 1
        if is_bulk(msg):
            self.bulk += 1
        self._add_gateway_verdicts(msg)

    def _add_gateway_verdicts(self, msg: Message) -> None:
        """関門と Microsoft 365 の判定・判定したサーバー・件名の印を数える。"""
        klms = msg.get("X-KLMS-AntiSpam-Status")
        if klms is not None:
            m = _KLMS_STATUS_RE.match(str(klms))
            self.klms_status[m.group(1).strip().lower() if m else "?"] += 1
        for header, regex, counter in (
            ("X-Forefront-Antispam-Report", _MS_SCL_RE, self.ms_scl),
            ("X-Microsoft-Antispam", _MS_BCL_RE, self.ms_bcl),
        ):
            value = msg.get(header)
            if value is None:
                continue
            m = regex.search(str(value))
            counter[m.group(1) if m else "?"] += 1
        ids: set[str] = set()
        for header in msg.get_all("Authentication-Results") or []:
            m = _AUTHSERV_ID_RE.match(str(header))
            ids.add(m.group(1).lower() if m and "=" not in m.group(1) else "(なし)")
        for item in ids:
            self.authserv_ids[item] += 1
        subject = msg.get("Subject")
        if subject is not None and _SUBJECT_SPAM_TAG_RE.match(_decoded(str(subject))):
            self.subject_spam_tag += 1

    def to_dict(self) -> dict[str, object]:
        return {
            "total": self.total,
            "present": dict(self.present),
            "spam_header_names": dict(self.spam_header_names),
            "spam_flag": dict(self.spam_flag),
            "spam_status": dict(self.spam_status),
            "score_buckets": dict(self.score_buckets),
            "auth_results": dict(self.auth_results),
            "subject_encodings": dict(self.subject_encodings),
            "bulk": self.bulk,
            "klms_status": dict(self.klms_status),
            "ms_scl": dict(self.ms_scl),
            "ms_bcl": dict(self.ms_bcl),
            "authserv_ids": _common_only(self.authserv_ids, AUTHSERV_MIN_COUNT),
            "subject_spam_tag": self.subject_spam_tag,
        }


def _common_only(counter: Counter[str], min_count: int) -> dict[str, int]:
    """少ない項目を「(その他)」にまとめる。"""
    result: dict[str, int] = {}
    rest = 0
    for key, count in counter.most_common():
        if count >= min_count:
            result[key] = count
        else:
            rest += count
    if rest:
        result["(その他)"] = rest
    return result


def _decoded(value: str) -> str:
    """符号化された件名を読める形にする。壊れていれば元のまま返す。"""
    try:
        return str(make_header(decode_header(value)))
    except (HeaderParseError, LookupError, UnicodeDecodeError, ValueError):
        return value


def survey_headers(raw_headers: Iterable[bytes]) -> HeaderSurvey:
    result = HeaderSurvey()
    for raw in raw_headers:
        result.add(parse_headers(raw))
    return result


def _recipients(msg: Message, names: tuple[str, ...] = ("To", "Cc", "Bcc")) -> set[str]:
    values = [str(v) for name in names for v in (msg.get_all(name) or [])]
    return {addr.strip().lower() for _, addr in getaddresses(values) if "@" in addr}


def count_distinct_recipients(raw_headers: Iterable[bytes], exclude: frozenset[str] = frozenset()) -> int:
    """送信済みのメールの宛先（To・Cc・Bcc）の異なるアドレスの数。`exclude`（自分）は数えない。アドレスそのものは返さない。"""
    addresses: set[str] = set()
    for raw in raw_headers:
        addresses |= _recipients(parse_headers(raw))
    return len(addresses - exclude)


def is_self_sent(msg: Message, self_addresses: frozenset[str]) -> bool:
    """差出人が自分で、hibi のブリーフィングではないメール（送信済みの控え）。"""
    sender = parseaddr(str(msg.get("From", "")))[1].strip().lower()
    return sender in self_addresses and msg.get("X-Hibi-Briefing") is None


def survey_self_copies(raw_headers: Iterable[bytes], self_addresses: frozenset[str]) -> dict[str, int]:
    """受信箱に届いた送信済みの控えを数える（件数だけ）。

    - bcc_copy：宛先（To・Cc）に自分が無い。Bcc で自分に送った控え
    - self_only：宛先が自分だけ。メモや自動の通知
    - with_others：宛先に自分と他人がいる
    - replies：`In-Reply-To` がある（返信済みの判定に使える）
    """
    counts = {"total": 0, "bcc_copy": 0, "self_only": 0, "with_others": 0, "replies": 0, "distinct_recipients": 0}
    others: set[str] = set()
    for raw in raw_headers:
        msg = parse_headers(raw)
        if not is_self_sent(msg, self_addresses):
            continue
        counts["total"] += 1
        visible = _recipients(msg, ("To", "Cc"))
        if not visible & self_addresses:
            counts["bcc_copy"] += 1
        elif visible <= self_addresses:
            counts["self_only"] += 1
        else:
            counts["with_others"] += 1
        if msg.get("In-Reply-To"):
            counts["replies"] += 1
        others |= _recipients(msg) - self_addresses
    counts["distinct_recipients"] = len(others)
    return counts
