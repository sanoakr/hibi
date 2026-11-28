"""規則による仕分け（design.md §5.1・§5.1.1）。LLM は使わない。

区分（先に当たったものを採る）:
- hibi：hibi 自身のブリーフィング（`X-Hibi-Briefing`）。読み飛ばす
- self：差出人が自分（送信済みの控え）
- spam：サーバーの迷惑判定
- suspect：なりすましの疑い（信頼するサーバーの認証が失敗、表示名の偽装）
- bounce：配送エラーの通知。中身を読んで、自分の送信の失敗はブリーフィングに出し、転送の拒否は元のメールを迷惑メールにする
- bulk / notice：一斉送信・自動通知（notice は組織のドメインから。締切だけ探す対象）
- correspondent：送信済みの宛先にいる相手
- direct / cc：自分が To / Cc
- notice は、自分が宛先に無い組織からのメール（List-Id の無い組織内のメーリングリスト）も含む
- other：上のどれでもない（家の共用アドレス宛て、Bcc で届いたものなど）

迷惑メールとなりすましの疑いは捨てる（取りこぼしより混入を避ける、2026-11-21 の決定）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from email.message import Message

from hibi.mail.headers import is_bulk, spam_score
from hibi.mail.parse import MessageMeta, is_dsn

# サーバーの迷惑判定の点数がこれ以上なら迷惑メール（SpamAssassin の既定のしきい値）
SPAM_SCORE_THRESHOLD = 5.0
DROPPED_CATEGORIES = frozenset({"hibi", "spam", "suspect"})
# ブリーフィングの「新着」に載せる区分
ATTENTION_CATEGORIES = frozenset({"correspondent", "direct", "cc"})
# 本文を取る区分（P2 の抽出に使う）
BODY_CATEGORIES = frozenset({"correspondent", "direct", "cc", "notice", "other"})
_NOREPLY_RE = re.compile(r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster|bounces?|notifications?)([+._-]|$)", re.IGNORECASE)
_AUTH_RESULT_RE = re.compile(r"\b(spf|dkim|dmarc)\s*=\s*([a-z]+)", re.IGNORECASE)
_AUTHSERV_ID_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9.-]{0,252})\s*;")
_EMBEDDED_ADDR_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_FAIL = frozenset({"fail", "softfail", "permerror"})
# 文字の向きを変える制御文字。表示名や件名の見た目をごまかすフィッシングに使われる
_BIDI_CONTROL_RE = re.compile("[\u202a-\u202e\u2066-\u2069]")
# multipart/report でない古い形の配送エラーの通知
_DAEMON_RE = re.compile(r"^(mailer-daemon|postmaster)$", re.IGNORECASE)
_BOUNCE_SUBJECT_RE = re.compile(r"undeliver|returned mail|delivery (status notification|failure)|failure notice|配送|不達|エラー", re.IGNORECASE)


@dataclass(frozen=True)
class Rules:
    """仕分けの規則の設定。"""

    self_addresses: frozenset[str]
    known_correspondents: frozenset[str] = frozenset()
    trusted_authserv_ids: frozenset[str] = frozenset()
    org_domains: tuple[str, ...] = ()
    org_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class Verdict:
    category: str
    reasons: tuple[str, ...] = field(default_factory=tuple)
    first_contact: bool = False

    @property
    def dropped(self) -> bool:
        return self.category in DROPPED_CATEGORIES


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].lower() if "@" in addr else ""


def in_domains(addr_or_domain: str, domains: tuple[str, ...]) -> bool:
    domain = _domain(addr_or_domain) if "@" in addr_or_domain else addr_or_domain.lower()
    return any(domain == d or domain.endswith("." + d) for d in domains)


def server_spam(msg: Message) -> str | None:
    """サーバーが迷惑と判定していれば理由を返す。"""
    if (msg.get("X-Spam-Flag") or "").strip().upper() == "YES":
        return "X-Spam-Flag"
    status = (msg.get("X-Spam-Status") or "").strip().lower()
    if status.startswith("yes"):
        return "X-Spam-Status"
    klms = (msg.get("X-KLMS-AntiSpam-Status") or "").strip().lower()
    if klms.startswith("spam"):
        return "X-KLMS-AntiSpam-Status"
    score = spam_score(msg)
    if score is not None and score >= SPAM_SCORE_THRESHOLD:
        return f"spam-score {score:g}"
    return None


def trusted_auth_failure(msg: Message, trusted: frozenset[str]) -> str | None:
    """信頼するサーバーが付けた Authentication-Results で、DMARC 失敗か SPF と DKIM の両方の失敗があれば理由を返す。"""
    if not trusted:
        return None
    for header in msg.get_all("Authentication-Results") or []:
        text = str(header)
        match = _AUTHSERV_ID_RE.match(text)
        if not match or match.group(1).lower() not in trusted:
            continue
        results: dict[str, str] = {}
        for method, result in _AUTH_RESULT_RE.findall(text):
            results.setdefault(method.lower(), result.lower())
        if results.get("dmarc") in _FAIL:
            return "dmarc=fail"
        if results.get("spf") in _FAIL and results.get("dkim") in _FAIL | {"none"}:
            return f"spf={results['spf']} dkim={results.get('dkim')}"
        # 一番上の（関門に一番近い）信頼するサーバーの結果だけを使う
        return None
    return None


def display_name_spoof(meta: MessageMeta, rules: Rules) -> str | None:
    """表示名の偽装：組織の名前を名乗るのに組織のドメインでない、表示名に別のドメインのアドレスを入れている。"""
    name = meta.from_name
    if not name:
        return None
    sender_domain = _domain(meta.from_addr)
    if rules.org_domains and not in_domains(meta.from_addr, rules.org_domains):
        lowered = name.lower()
        if any(org.lower() in lowered for org in rules.org_names):
            return "表示名が組織を名乗るがドメインが違う"
    for embedded in _EMBEDDED_ADDR_RE.findall(name):
        if embedded.lower() != sender_domain:
            return "表示名に別のドメインのアドレス"
    return None


def classify(meta: MessageMeta, rules: Rules) -> Verdict:
    msg = meta.headers
    if msg.get("X-Hibi-Briefing") is not None:
        return Verdict("hibi", ("X-Hibi-Briefing",))
    if meta.from_addr in rules.self_addresses:
        return Verdict("self")
    reason = server_spam(msg)
    if reason:
        return Verdict("spam", (reason,))
    if _BIDI_CONTROL_RE.search(meta.from_name) or _BIDI_CONTROL_RE.search(meta.subject):
        return Verdict("spam", ("表示名・件名に文字の向きの制御文字",))
    if is_dsn(msg) or (_DAEMON_RE.match(meta.from_addr.split("@", 1)[0]) and _BOUNCE_SUBJECT_RE.search(meta.subject)):
        return Verdict("bounce", ("配送エラーの通知",))
    known = meta.from_addr in rules.known_correspondents
    # やり取りのある相手は、認証の失敗でだけ疑う（表示名に組織の名前を入れる取引先がいるため、design.md §5.1.1）
    reason = trusted_auth_failure(msg, rules.trusted_authserv_ids) or (None if known else display_name_spoof(meta, rules))
    if reason:
        return Verdict("suspect", (reason,))
    first_contact = not known and not in_domains(meta.from_addr, rules.org_domains)
    local = meta.from_addr.split("@", 1)[0]
    if is_bulk(msg) or _NOREPLY_RE.match(local):
        category = "notice" if in_domains(meta.from_addr, rules.org_domains) else "bulk"
        return Verdict(category, ("bulk",), first_contact)
    if known:
        return Verdict("correspondent")
    if rules.self_addresses & set(meta.to_addrs):
        return Verdict("direct", (), first_contact)
    if rules.self_addresses & set(meta.cc_addrs):
        return Verdict("cc", (), first_contact)
    # 自分が宛先に無い組織のメール（List-Id の無い組織内のメーリングリストなど）は、組織の通知として締切だけ探す
    if in_domains(meta.from_addr, rules.org_domains):
        return Verdict("notice", ("組織のメーリングリスト",), first_contact)
    return Verdict("other", (), first_contact)
