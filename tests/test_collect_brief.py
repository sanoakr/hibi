"""取り込みとブリーフィングの試験。偽の IMAP と メモリ上の DB を使う（合成データのみ）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from hibi.brief import build_briefing, render_html, render_text
from hibi.calendar.collect import collect_calendars, normalize_event
from hibi.config import parse_config
from hibi.mail.collect import MailCollector
from hibi.mail.imap_ro import Folder, MailboxInfo, validate_fetch_items
from hibi.store import Store

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 22, 6, 30, tzinfo=JST)
CONFIG = parse_config(
    {
        "mail": [
            {"id": "a", "imap_host": "a.example.jp", "username": "u", "address": "me@example.jp"},
            {"id": "b", "imap_host": "b.example.jp", "username": "u", "address": "me@example.org"},
        ],
        "calendar": {"read": ["me@example.com"], "share_with": "me@example.com"},
        "rules": {"org_domains": ["example.ac.jp"]},
    }
)


def _mail(mid: str, frm: str, to: str, subject: str, extra: str = "", body: str = "body") -> bytes:
    return (
        f"Message-ID: <{mid}>\r\nFrom: {frm}\r\nTo: {to}\r\nSubject: {subject}\r\n"
        f"Date: Sat, 21 Nov 2026 10:00:00 +0900\r\n{extra}Content-Type: text/plain; charset=utf-8\r\n\r\n{body}\r\n"
    ).encode()


class FakeImap:
    """フォルダごとに {UID: (受け取りの日時, 原文)} を持つ。"""

    def __init__(self, folders: dict[str, dict[int, tuple[datetime, bytes]]], validity: int = 7) -> None:
        self.folders = folders
        self.validity = validity
        self.selected = ""
        self.fetch_log: list[str] = []

    def login(self, user: str, password: str) -> None:
        pass

    def list_folders(self) -> list[Folder]:
        flags = {"INBOX": set(), "Sent": {"\\Sent"}, "Junk": {"\\Junk"}}
        return [Folder(raw_name=n, name=n, flags=frozenset(flags[n])) for n in self.folders]

    def examine(self, raw: str) -> MailboxInfo:
        self.selected = raw
        return MailboxInfo(name=raw, exists=len(self.folders[raw]), uidvalidity=self.validity)

    def uid_search(self, *criteria: str) -> list[int]:
        msgs = self.folders[self.selected]
        if criteria[0] == "UID":
            low = int(criteria[1].split(":")[0])
            found = [u for u in msgs if u >= low]
            return found or [max(msgs)]  # IMAP の "N:*" と同じく、最後の 1 通は必ず返す
        return list(msgs)

    def uid_fetch(self, uids: list[int], items: str) -> list[object]:
        validate_fetch_items(items)
        self.fetch_log.append(items)
        out: list[object] = []
        for uid in uids:
            when, raw = self.folders[self.selected][uid]
            date = when.strftime('%d-%b-%Y %H:%M:%S %z')
            if "BODY.PEEK[]" in items:
                section, data = "BODY[]", raw
            else:
                section, data = "BODY[HEADER]", raw.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
            meta = f'{uid} (UID {uid} FLAGS (\\Seen) INTERNALDATE "{date}" RFC822.SIZE {len(raw)} {section} {{{len(data)}}}'
            out.append((meta.encode(), data))
            out.append(b")")
        return out

    def logout(self) -> None:
        pass


def _servers() -> dict[str, FakeImap]:
    t = NOW - timedelta(hours=10)
    a = FakeImap(
        {
            "INBOX": {
                1: (t, _mail("m1", "Hanako <hanako@example.net>", "me@example.jp", "相談")),
                2: (t, _mail("m2", "spam@example.biz", "me@example.jp", "当選")),  # b の Junk にある
                3: (t, _mail("m3", "news@example.com", "me@example.jp", "ニュース", "List-Id: <n.example.com>\r\n")),
                4: (t, _mail("m4", "jimu@example.ac.jp", "all@example.ac.jp", "締切のお知らせ")),
                5: (t, _mail("m5", "me@example.jp", "taro@example.net", "Re: 件", "In-Reply-To: <m6>\r\n")),
            }
        }
    )
    b = FakeImap(
        {
            "INBOX": {
                1: (t, _mail("m1", "Hanako <hanako@example.net>", "me@example.jp", "相談")),  # a からの転送で重なる
                2: (t, _mail("m6", "Taro <taro@example.net>", "me@example.org", "件")),  # 返信済み
            },
            "Sent": {1: (t, _mail("s1", "me@example.org", "friend@example.net", "やあ"))},
            "Junk": {1: (t, _mail("m2", "spam@example.biz", "me@example.jp", "当選"))},
        }
    )
    return {"a.example.jp": a, "b.example.jp": b}


def _collect(store: Store, servers: dict[str, FakeImap]) -> MailCollector:
    collector = MailCollector(CONFIG, lambda name: "pw", store, connect=lambda host, port: servers[host], now=NOW)
    collector.run()
    return collector


def test_collect_classifies_dedups_and_reads_bodies_without_seen() -> None:
    store = Store.memory()
    servers = _servers()
    collector = _collect(store, servers)
    assert collector.errors == []
    cats = dict(store.conn.execute("SELECT account || ':' || message_id, category FROM messages").fetchall())
    assert cats["a:<m1>"] == "direct"
    assert cats["a:<m2>"] == "spam"  # 別のアカウントの迷惑メールのフォルダにある
    assert cats["a:<m3>"] == "bulk" and cats["a:<m4>"] == "notice" and cats["a:<m5>"] == "self"
    assert cats["b:<s1>"] == "self" and cats["b:<m2>"] == "spam"
    # 本文は 1 通につき 1 回だけ取る（転送で重なったものは取り直さない）
    bodies = store.conn.execute("SELECT COUNT(*) FROM messages WHERE body_text IS NOT NULL AND message_id = '<m1>'").fetchone()[0]
    assert bodies == 1
    # 取り出しは BODY.PEEK だけ（既読の印を付けない）
    for server in servers.values():
        assert all("PEEK" in items for items in server.fetch_log)


def test_collect_is_incremental_and_resets_on_uidvalidity_change() -> None:
    store = Store.memory()
    servers = _servers()
    _collect(store, servers)
    count = store.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    again = _collect(store, servers)
    assert all(r.new == 0 for r in again.results)
    assert store.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == count
    servers["a.example.jp"].folders["INBOX"][6] = (NOW, _mail("m7", "x@example.net", "me@example.jp", "新"))
    assert sum(r.new for r in _collect(store, servers).results) == 1
    servers["a.example.jp"].validity = 8
    reset = _collect(store, servers)
    assert any(r.reset and r.account == "a" for r in reset.results)


class FakeCalendar:
    def find_proposal_calendar(self) -> dict[str, str]:
        return {"id": "proposal@group"}

    def list_events(self, calendar_id: str, start: datetime, end: datetime) -> list[dict[str, object]]:
        if calendar_id == "proposal@group":
            return [{"id": "p1", "summary": "作業枠", "start": {"dateTime": "2026-11-22T13:00:00+09:00"}, "end": {"dateTime": "2026-11-22T14:00:00+09:00"}}]
        return [
            {"id": "e1", "summary": "会議 A", "start": {"dateTime": "2026-11-22T10:00:00+09:00"}, "end": {"dateTime": "2026-11-22T11:00:00+09:00"}},
            {"id": "e2", "summary": "会議 B", "start": {"dateTime": "2026-11-22T10:30:00+09:00"}, "end": {"dateTime": "2026-11-22T11:30:00+09:00"}},
            {"id": "e3", "summary": "休日", "start": {"date": "2026-11-23"}, "end": {"date": "2026-11-24"}},
            {"id": "e4", "status": "cancelled"},
        ]


def test_normalize_event_skips_cancelled() -> None:
    assert normalize_event({"id": "x", "status": "cancelled"}) is None
    row = normalize_event({"id": "x", "start": {"date": "2026-11-23"}, "end": {"date": "2026-11-24"}})
    assert row is not None and row["all_day"] == 1


def test_briefing_contents() -> None:
    store = Store.memory()
    _collect(store, _servers())
    collect_calendars(CONFIG, FakeCalendar(), store, now=NOW)  # type: ignore[arg-type]
    run = store.start_run("collect")
    store.finish_run(run, True, "ok")
    # 実行の記録は実際の時刻になるので、試験の「今」の直前に合わせる
    store.conn.execute("UPDATE runs SET finished_at = ? WHERE id = ?", ((NOW - timedelta(minutes=10)).isoformat(), run))
    b = build_briefing(store, {"proposal@group"}, now=NOW)
    assert [m.subject for m in b.new_mail] == ["相談"]  # 重なりは 1 通、返信済み・迷惑・一斉送信は除く
    assert b.notices == ["jimu@example.ac.jp — 締切のお知らせ"]
    assert b.dropped == {"spam": 1, "bulk": 1}
    today = [e.label() for e in b.events[NOW.date()]]
    assert today == ["10:00–11:00 会議 A", "10:30–11:30 会議 B", "13:00–14:00 ［提案］作業枠"]
    assert len(b.conflicts) == 1  # 提案は重複に数えない
    assert [e.label() for e in b.events[NOW.date() + timedelta(days=1)]] == ["終日 休日"]
    assert len(b.events) == 3 and b.events[NOW.date() + timedelta(days=2)] == []  # 今日から 3 日分（明後日まで）
    assert b.warnings == []
    text = render_text(b)
    assert "■ 今日の予定 11/22（日）" in text and "相談" in text
    assert "■ 明後日の予定 11/24（火）" in text
    assert "&lt;" not in text and "<li>" in render_html(b)


def test_briefing_warns_when_collect_is_stale() -> None:
    store = Store.memory()
    b = build_briefing(store, set(), now=NOW)
    assert any("1 時間以上" in w for w in b.warnings)
    store.mark_briefing("2026-11-22", "<x@y>")
    assert store.briefing_sent("2026-11-22")


def _dsn(orig_from: str, orig_mid: str, diag: str) -> bytes:
    return (
        "Message-ID: <dsn-" + orig_mid + ">\r\nFrom: MAILER-DAEMON@relay.example.ac.jp\r\nTo: me@example.jp\r\n"
        "Subject: Undelivered Mail Returned to Sender\r\nDate: Sat, 21 Nov 2026 16:00:00 +0900\r\n"
        'Content-Type: multipart/report; report-type=delivery-status; boundary="b"\r\n\r\n'
        "--b\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; relay\r\n\r\n"
        f"Final-Recipient: rfc822; someone@example.net\r\nAction: failed\r\nStatus: 5.1.1\r\nDiagnostic-Code: smtp; {diag}\r\n\r\n"
        f"--b\r\nContent-Type: text/rfc822-headers\r\n\r\nFrom: {orig_from}\r\nSubject: orig\r\nMessage-ID: <{orig_mid}>\r\n\r\n--b--\r\n"
    ).encode()


def test_bounces_mark_forwarded_spam_and_report_own_failures() -> None:
    store = Store.memory()
    servers = _servers()
    t = NOW - timedelta(hours=5)
    inbox = servers["a.example.jp"].folders["INBOX"]
    inbox[10] = (t, _mail("phish1", "p@phish.example", "me@example.jp", "更新"))
    inbox[11] = (t, _dsn("p@phish.example", "phish1", "550 rejected by content scan"))
    inbox[12] = (t, _dsn("me@example.jp", "mine1", "550 5.1.1 user unknown"))
    _collect(store, servers)
    cats = dict(store.conn.execute("SELECT message_id, category FROM messages WHERE account = 'a'").fetchall())
    assert cats["<phish1>"] == "spam"  # 転送先の検査で断られた元のメール
    assert cats["<dsn-phish1>"] == "bounce" and cats["<dsn-mine1>"] == "bounce"
    run = store.start_run("collect")
    store.finish_run(run, True, "ok")
    b = build_briefing(store, set(), now=NOW)
    assert len(b.undelivered) == 1 and "someone@example.net" in b.undelivered[0] and "user unknown" in b.undelivered[0]
    assert "更新" not in [m.subject for m in b.new_mail]
    assert all("Undelivered" not in n for n in b.notices)
