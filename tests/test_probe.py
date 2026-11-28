"""接続確認の試験。偽の IMAP で、出力が集計だけになることを確かめる（合成データのみ）。"""
from __future__ import annotations

from datetime import date
from pathlib import Path

from hibi.config import MailAccount
from hibi.mail.imap_ro import Folder, MailboxInfo
from hibi.probe import daily_stats, folder_kind, format_report, pick_folder, probe_account
from hibi.secrets import write_secret

HEADER = b"From: Alice <alice@example.com>\r\nTo: me@example.jp\r\nSubject: secret-subject\r\nX-Spam-Flag: NO\r\n\r\n"


def _folder(raw: str, flags: set[str] | None = None, name: str | None = None) -> Folder:
    return Folder(raw_name=raw, name=name or raw, flags=frozenset(flags or set()))


class FakeImap:
    def __init__(self) -> None:
        self.selected: str | None = None

    def capabilities(self):
        return frozenset({"IMAP4REV1", "IDLE", "SPECIAL-USE"})

    def login(self, user, password):
        assert password == "pw"

    def list_folders(self):
        return [
            _folder("INBOX"),
            _folder("Junk", {"\\Junk"}),
            _folder("&kAFP4W4IMOEw,DDr-", set(), "送信済メール"),
            _folder("Projects/Student Taro"),
        ]

    def status_messages(self, raw):
        return 10

    def examine(self, raw):
        self.selected = raw
        return MailboxInfo(name=raw, exists=10, uidvalidity=1)

    def uid_search(self, *criteria):
        return [1, 2, 3]

    def uid_fetch(self, uids, items):
        if "INTERNALDATE" in items:
            return [b'%d (UID %d INTERNALDATE "20-Nov-2026 10:00:00 +0900")' % (u, u) for u in uids]
        return [(b"%d (UID %d BODY[HEADER] {%d}" % (u, u, len(HEADER)), HEADER) for u in uids]

    def logout(self):
        pass


def test_folder_kind_by_flag_and_name() -> None:
    assert folder_kind(_folder("INBOX")) == "inbox"
    assert folder_kind(_folder("x", {"\\Sent"})) == "sent"
    assert folder_kind(_folder("x", set(), "迷惑メール")) == "junk"
    assert folder_kind(_folder("Projects/Student Taro")) is None
    folders = [_folder("Sent Items"), _folder("Sent", {"\\Sent"})]
    assert pick_folder(folders, "sent").raw_name == "Sent"  # type: ignore[union-attr]


def test_daily_stats_counts_empty_days() -> None:
    stats = daily_stats([date(2026, 11, 20)] * 4, date(2026, 11, 19), date(2026, 11, 20))
    assert stats == {"days": 2, "total": 4, "mean": 2.0, "median": 2.0, "max": 4}


def test_probe_outputs_aggregates_only(tmp_path: Path) -> None:
    write_secret(tmp_path, "imap-math", "pw")
    acct = MailAccount(id="math", imap_host="imap.example.jp", username="u", address="u@example.jp")
    report = probe_account(acct, tmp_path, days=3, connect=lambda h, p: FakeImap(), today=date(2026, 11, 21))
    assert report["inbox_volume"]["total"] == 3  # type: ignore[index]
    assert report["inbox_headers"]["spam_flag"] == {"NO": 3}  # type: ignore[index]
    assert report["sent"]["distinct_recipients_last_year"] == 1  # type: ignore[index]
    assert report["folders"]["other_count"] == 1  # type: ignore[index]
    # 偽の受信箱のメールは差出人が他人なので、控えは 0
    assert report["inbox_self_copies"]["total"] == 0  # type: ignore[index]
    text = format_report(report) + repr(report)
    for leaked in ("alice", "secret-subject", "Student Taro", "me@example.jp"):
        assert leaked not in text
