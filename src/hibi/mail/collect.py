"""メールの取り込み（design.md §5.1）。IMAP は読み取り専用で、前回の続き（UID の差分）だけを取る。

フォルダごとの扱い:
- sent（送信済み）：ヘッダだけ。「やり取りのある相手」と「返信済み」に使う
- junk（迷惑メール）：Message-ID などのヘッダだけ。メールソフトのフィルタの判定として、別のアカウントの同じメールも捨てる
- inbox（受信箱）：ヘッダを取って規則で仕分け（classify.py）、通ったものだけ本文を取る

順番は、全アカウントの sent → junk → inbox。やり取りのある相手と迷惑メールの判定を先にそろえるため。
最初の回は、受信箱と送信済みは 1 年分、迷惑メールは 30 日分のヘッダを取る。本文は 60 日以内のものだけ。
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from hibi.config import AppConfig, MailAccount
from hibi.mail.classify import BODY_CATEGORIES, Rules, classify
from hibi.mail.imap_ro import Folder, ReadOnlyImap, imap_date, iter_fetch_items, parse_internaldate, parse_uid
from hibi.mail.parse import MessageMeta, body_to_text, extract_invites, parse_bounce, parse_meta
from hibi.probe import pick_folder
from hibi.store import Store, now_iso

HEADER_DAYS = 365
JUNK_DAYS = 30
BODY_DAYS = 60
# これより大きいメールは本文を取らない（添付の多いメール）
MAX_BODY_FETCH_BYTES = 10 * 1024 * 1024
BODY_FETCH_CHUNK = 20
HEADER_FETCH_CHUNK = 200
JUNK_HEADER_FIELDS = "MESSAGE-ID FROM DATE"
FOLDER_ORDER = ("sent", "junk", "inbox")
# 転送先が中身を見て断った（迷惑メール・ウイルスの判定）ことを示す配送エラーの理由
_CONTENT_REJECT_RE = re.compile(r"content scan|spam|virus|malware|phish", re.IGNORECASE)
_SIZE_RE_KEY = b"RFC822.SIZE "


@dataclass
class FolderResult:
    account: str
    folder_kind: str
    new: int = 0
    bodies: int = 0
    reset: bool = False
    categories: dict[str, int] = field(default_factory=dict)


def _parse_size(meta: bytes) -> int | None:
    pos = meta.find(_SIZE_RE_KEY)
    if pos < 0:
        return None
    digits = meta[pos + len(_SIZE_RE_KEY) :].split(maxsplit=1)[0].rstrip(b")")
    return int(digits) if digits.isdigit() else None


def _parse_flags(meta: bytes) -> str:
    pos = meta.find(b"FLAGS (")
    if pos < 0:
        return ""
    end = meta.find(b")", pos)
    return meta[pos + len(b"FLAGS (") : end].decode("ascii", errors="replace")


def _received_at(meta: bytes, fallback: datetime) -> datetime:
    stamp = parse_internaldate(meta)
    return stamp.astimezone() if stamp is not None else fallback


@dataclass(frozen=True)
class Fetched:
    uid: int
    meta: MessageMeta
    received_at: datetime
    size: int | None
    flags: str


def _fetch_headers(imap: ReadOnlyImap, uids: list[int], section: str, now: datetime) -> list[Fetched]:
    items = f"(UID FLAGS INTERNALDATE RFC822.SIZE {section})"
    result: list[Fetched] = []
    for start in range(0, len(uids), HEADER_FETCH_CHUNK):
        for meta_line, literal in iter_fetch_items(imap.uid_fetch(uids[start : start + HEADER_FETCH_CHUNK], items)):
            uid = parse_uid(meta_line)
            if uid is None or literal is None:
                continue
            result.append(Fetched(uid, parse_meta(literal), _received_at(meta_line, now), _parse_size(meta_line), _parse_flags(meta_line)))
    return result


def _new_uids(imap: ReadOnlyImap, store: Store, acct: MailAccount, folder: Folder, kind: str, now: datetime) -> tuple[list[int], int, bool]:
    """新しい UID と UIDVALIDITY を返す。UIDVALIDITY が変わっていれば写しを消して読み直す。"""
    info = imap.examine(folder.raw_name)
    validity = info.uidvalidity or 0
    state = store.folder_state(acct.id, folder.raw_name)
    reset = False
    if state is not None and state.uidvalidity != validity:
        store.drop_folder(acct.id, folder.raw_name)
        state = None
        reset = True
    if state is None or state.last_uid == 0:
        days = JUNK_DAYS if kind == "junk" else HEADER_DAYS
        uids = imap.uid_search("SINCE", imap_date((now - timedelta(days=days)).date()))
    else:
        # "N:*" は、N より大きい UID が無くても最後の 1 通を返すので、ここで除く
        uids = [u for u in imap.uid_search("UID", f"{state.last_uid + 1}:*") if u > state.last_uid]
    return sorted(uids), validity, reset


def _row(acct: MailAccount, folder: Folder, kind: str, validity: int, f: Fetched) -> dict[str, object]:
    m = f.meta
    return {
        "account": acct.id,
        "folder": folder.raw_name,
        "folder_kind": kind,
        "uidvalidity": validity,
        "uid": f.uid,
        "message_id": m.message_id,
        "in_reply_to": " ".join(m.in_reply_to),
        "refs": " ".join(m.refs),
        "thread_key": m.thread_key,
        "from_addr": m.from_addr,
        "from_name": m.from_name,
        "to_addrs": ",".join(m.to_addrs),
        "cc_addrs": ",".join(m.cc_addrs),
        "subject": m.subject,
        "sent_at": m.sent_at.isoformat() if m.sent_at else None,
        "received_at": f.received_at.isoformat(timespec="seconds"),
        "size": f.size,
        "flags": f.flags,
        "created_at": now_iso(),
    }


class MailCollector:
    """全アカウントの取り込み。1 回の実行で 1 つ作る。"""

    def __init__(
        self,
        config: AppConfig,
        home_secret: Callable[[str], str],
        store: Store,
        connect: Callable[[str, int], ReadOnlyImap] = ReadOnlyImap.connect,
        now: datetime | None = None,
    ) -> None:
        self.config = config
        self.secret = home_secret
        self.store = store
        self.connect = connect
        self.now = now or datetime.now().astimezone()
        self.results: list[FolderResult] = []
        self.errors: list[str] = []

    def _rules(self) -> Rules:
        rules_cfg = self.config.rules
        self_addrs = self.config.self_addresses
        return Rules(
            self_addresses=self_addrs,
            known_correspondents=frozenset(self.store.known_correspondents() - self_addrs),
            trusted_authserv_ids=rules_cfg.trusted_authserv_ids,
            org_domains=rules_cfg.org_domains,
            org_names=rules_cfg.org_names,
        )

    def run(self) -> None:
        sessions: dict[str, tuple[ReadOnlyImap, list[Folder]]] = {}
        try:
            for acct in self.config.mail:
                try:
                    imap = self.connect(acct.imap_host, acct.imap_port)
                    imap.login(acct.username, self.secret(acct.secret_name))
                    sessions[acct.id] = (imap, imap.list_folders())
                except Exception as exc:  # noqa: BLE001 1 つのアカウントの失敗で他を止めない
                    self.errors.append(f"{acct.id}: {type(exc).__name__}: {exc}")
            for kind in FOLDER_ORDER:
                for acct in self.config.mail:
                    if acct.id not in sessions:
                        continue
                    imap, folders = sessions[acct.id]
                    folder = pick_folder(folders, kind)
                    if folder is None:
                        continue
                    try:
                        self.results.append(self._collect_folder(imap, acct, folder, kind))
                        self.store.conn.commit()
                    except Exception as exc:  # noqa: BLE001
                        self.store.conn.rollback()
                        self.errors.append(f"{acct.id}/{kind}: {type(exc).__name__}: {exc}")
        finally:
            for imap, _ in sessions.values():
                imap.logout()

    def _collect_folder(self, imap: ReadOnlyImap, acct: MailAccount, folder: Folder, kind: str) -> FolderResult:
        result = FolderResult(acct.id, kind)
        uids, validity, result.reset = _new_uids(imap, self.store, acct, folder, kind, self.now)
        if not uids:
            self._save_state(acct, folder, validity)
            return result
        section = f"BODY.PEEK[HEADER.FIELDS ({JUNK_HEADER_FIELDS})]" if kind == "junk" else "BODY.PEEK[HEADER]"
        fetched = _fetch_headers(imap, uids, section, self.now)
        rules = self._rules()
        dropped_ids = self.store.message_ids_in(("spam", "suspect"))
        to_body: list[tuple[int, int]] = []  # (UID, 行の id)
        body_since = self.now - timedelta(days=BODY_DAYS)
        for f in fetched:
            row = _row(acct, folder, kind, validity, f)
            if kind == "junk":
                row.update(category="spam", reasons="迷惑メールのフォルダ", self_sent=0)
            elif kind == "sent":
                row.update(category="self", reasons="送信済みのフォルダ", self_sent=1)
            else:
                verdict = classify(f.meta, rules)
                if verdict.category not in ("hibi", "spam", "suspect") and f.meta.message_id in dropped_ids:
                    verdict_category, reasons = "spam", "別のアカウントで迷惑メール"
                else:
                    verdict_category, reasons = verdict.category, " / ".join(verdict.reasons)
                row.update(
                    category=verdict_category,
                    reasons=reasons,
                    self_sent=int(verdict_category == "self"),
                    first_contact=int(verdict.first_contact),
                )
            rowid = self.store.insert_message(row)
            if rowid is None:
                continue
            result.new += 1
            category = str(row["category"])
            result.categories[category] = result.categories.get(category, 0) + 1
            if kind == "inbox" and category == "bounce" and (f.size or 0) <= MAX_BODY_FETCH_BYTES:
                to_body.append((f.uid, rowid))
            elif (
                kind == "inbox"
                and category in BODY_CATEGORIES
                and f.received_at >= body_since
                and (f.size or 0) <= MAX_BODY_FETCH_BYTES
                and not (f.meta.message_id and self.store.has_body(f.meta.message_id))
            ):
                to_body.append((f.uid, rowid))
        result.bodies = self._fetch_bodies(imap, to_body)
        self._save_state(acct, folder, validity, max(uids))
        return result

    def _fetch_bodies(self, imap: ReadOnlyImap, targets: list[tuple[int, int]]) -> int:
        rowid_by_uid = dict(targets)
        count = 0
        uids = sorted(rowid_by_uid)
        for start in range(0, len(uids), BODY_FETCH_CHUNK):
            for meta_line, literal in iter_fetch_items(imap.uid_fetch(uids[start : start + BODY_FETCH_CHUNK], "(UID BODY.PEEK[])")):
                uid = parse_uid(meta_line)
                if uid is None or literal is None or uid not in rowid_by_uid:
                    continue
                rowid = rowid_by_uid[uid]
                self.store.conn.execute(
                    "UPDATE messages SET body_text = ?, body_fetched_at = ? WHERE id = ?", (body_to_text(literal), now_iso(), rowid)
                )
                for invite in extract_invites(literal):
                    self.store.insert_invite(rowid, invite.to_row())
                self._handle_bounce(rowid, literal)
                count += 1
        return count

    def _handle_bounce(self, rowid: int, raw: bytes) -> None:
        """配送エラーの通知なら記録する。転送が中身の検査で断られたものは、元のメールを迷惑メールにする。"""
        row = self.store.conn.execute("SELECT category FROM messages WHERE id = ?", (rowid,)).fetchone()
        if row is None or row["category"] != "bounce":
            return
        bounce = parse_bounce(raw)
        if bounce is None:
            return
        self_sent = bounce.original_from in self.config.self_addresses
        self.store.insert_bounce(rowid, bounce.to_row(), self_sent)
        if not self_sent and bounce.original_message_id and _CONTENT_REJECT_RE.search(bounce.diagnostic or ""):
            self.store.mark_spam(bounce.original_message_id, "転送先の検査で拒否")

    def _save_state(self, acct: MailAccount, folder: Folder, validity: int, last_uid: int | None = None) -> None:
        state = self.store.folder_state(acct.id, folder.raw_name)
        previous = state.last_uid if state and state.uidvalidity == validity else 0
        self.store.set_folder_state(acct.id, folder.raw_name, validity, max(previous, last_uid or 0))

    def purge(self) -> tuple[int, int]:
        """本文の保持期限（60 日）とヘッダの保持期限（1 年）を過ぎたものを消す。"""
        bodies = self.store.purge_bodies((self.now - timedelta(days=BODY_DAYS)).isoformat())
        headers = self.store.purge_messages((self.now - timedelta(days=HEADER_DAYS)).isoformat())
        self.store.conn.commit()
        return bodies, headers

