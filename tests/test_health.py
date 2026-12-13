"""毎日の点検の試験（偽の IMAP・SMTP・カレンダー。ネットワークには出ない）。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from hibi.config import parse_config
from hibi.health import (
    CheckResult,
    HealthReport,
    append_report,
    cert_days_left,
    check_calendar,
    check_imap,
    check_smtp,
    check_tls,
    daily_status,
    name_matches,
    notify_if_needed,
    read_history,
    streak,
)
from hibi.mail.imap_ro import MailboxInfo
from hibi.secrets import write_secret

CONFIG = parse_config(
    {
        "mail": [{"id": "math", "imap_host": "imap.example.jp", "username": "u", "address": "u@example.jp"}],
        "briefing": {"smtp_host": "smtp.example.jp", "from": "u@example.jp", "to": "u@example.jp"},
        "calendar": {"read": ["u@example.com"], "share_with": "u@example.com"},
    }
)


class FakeImap:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.examined: list[str] = []

    def login(self, user: str, password: str) -> None:
        if self.fail:
            raise OSError("login refused")

    def examine(self, raw: str) -> MailboxInfo:
        self.examined.append(raw)
        return MailboxInfo(name=raw, exists=42, uidvalidity=1)

    def logout(self) -> None:
        pass


class FakeSmtp:
    def __init__(self, *args: Any, starttls: bool = True, **kwargs: Any) -> None:
        self._starttls = starttls
        self.sock = None
        self.sent = False

    def __enter__(self) -> FakeSmtp:
        return self

    def __exit__(self, *exc: Any) -> None:
        pass

    def ehlo(self) -> None:
        pass

    def has_extn(self, name: str) -> bool:
        return self._starttls

    def starttls(self, context: Any = None) -> None:
        pass

    def noop(self) -> None:
        pass

    def send_message(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("点検では送らない")


class FakeCalendar:
    def __init__(self, proposal: bool = True) -> None:
        self.proposal = proposal

    def list_events(self, calendar_id: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        return [{"summary": "secret-title"}]

    def find_proposal_calendar(self) -> dict[str, Any] | None:
        return {"id": "p"} if self.proposal else None


def test_cert_days_left() -> None:
    now = datetime(2026, 11, 21, tzinfo=timezone.utc)
    assert cert_days_left({"notAfter": "Dec 27 13:19:17 2026 GMT"}, now) == 36


def test_check_imap_ok_and_failure(tmp_path: Path) -> None:
    write_secret(tmp_path, "imap-math", "pw")
    acct = CONFIG.account("math")
    fake = FakeImap()
    ok = check_imap(acct, tmp_path, connect=lambda h, p: fake, cert_days=lambda h, p: 5)
    assert ok.ok and "42" in ok.detail and fake.examined == ["INBOX"]
    assert ok.warning  # 証明書の残りが少ない
    bad = check_imap(acct, tmp_path, connect=lambda h, p: FakeImap(fail=True), cert_days=lambda h, p: 90)
    assert not bad.ok and "login refused" in bad.detail


def test_check_imap_without_cert_watch(tmp_path: Path) -> None:
    write_secret(tmp_path, "imap-shared", "pw")
    cfg = parse_config({"mail": [{"id": "shared", "imap_host": "imap.example.jp", "username": "u",
                                  "address": "u@example.jp", "cert_watch": False}]})
    asked: list[str] = []
    got = check_imap(cfg.account("shared"), tmp_path, connect=lambda h, p: FakeImap(),
                     cert_days=lambda h, p: asked.append(h) or 1)  # type: ignore[func-returns-value]
    # 自分で管理しないサーバーは、残りが少なくても警告しない（期限は問い合わせない）
    assert got.ok and not got.warning and asked == [] and "見張らない" in got.detail


def test_check_smtp_does_not_send() -> None:
    assert check_smtp(CONFIG.briefing, smtp_factory=FakeSmtp).ok  # type: ignore[arg-type]
    no_tls = check_smtp(CONFIG.briefing, smtp_factory=lambda *a, **k: FakeSmtp(starttls=False))  # type: ignore[arg-type]
    assert not no_tls.ok


def test_check_calendar_counts_only(tmp_path: Path) -> None:
    results = check_calendar(CONFIG, tmp_path, calendar_factory=lambda home: FakeCalendar())
    assert all(r.ok for r in results) and len(results) == 2
    assert "secret-title" not in repr(results)
    missing = check_calendar(CONFIG, tmp_path, calendar_factory=lambda home: FakeCalendar(proposal=False))
    assert not missing[-1].ok


def test_history_and_streak(tmp_path: Path) -> None:
    for day, ok in ((18, True), (19, False), (20, True), (21, True)):
        report = HealthReport(ts=f"2026-11-{day}T06:15:00+09:00", checks=[CheckResult("x", ok)])
        append_report(tmp_path, report)
    by_day = daily_status(read_history(tmp_path))
    assert streak(by_day, date(2026, 11, 21)) == 2  # 19 日の失敗で途切れる
    assert streak(by_day, date(2026, 11, 22)) == 2  # 今日の分がまだ無ければ昨日から数える
    assert streak(by_day, date(2026, 11, 24)) == 0  # 抜けた日があれば途切れる


def test_check_collect(tmp_path: Path) -> None:
    from hibi.health import check_collect
    from hibi.store import Store

    assert check_collect(tmp_path) is None  # まだ DB が無い
    store = Store.open(tmp_path)
    run = store.start_run("collect")
    store.finish_run(run, True, "ok")
    store.close()
    assert check_collect(tmp_path).ok  # type: ignore[union-attr]
    later = datetime.now().astimezone() + timedelta(hours=2)
    assert not check_collect(tmp_path, now=later).ok  # type: ignore[union-attr]


def test_notify_only_on_failure_or_warning(tmp_path: Path) -> None:
    sent: list[Any] = []

    def send(cfg: Any, msg: Any, home: Path) -> None:
        sent.append(msg)

    ok = HealthReport(ts="t", checks=[CheckResult("imap:math", True), CheckResult("smtp", True)])
    assert not notify_if_needed(CONFIG, tmp_path, ok, send=send)
    failed = HealthReport(ts="t", checks=[CheckResult("imap:math", False, "AUTHENTICATIONFAILED"), CheckResult("smtp", True)])
    assert notify_if_needed(CONFIG, tmp_path, failed, send=send)
    assert "失敗 1 件" in sent[-1]["Subject"] and sent[-1]["To"] == "u@example.jp"
    warned = HealthReport(ts="t", checks=[CheckResult("imap:math", True, warning="証明書の期限まで 10 日"), CheckResult("smtp", True)])
    assert notify_if_needed(CONFIG, tmp_path, warned, send=send)
    # SMTP が壊れていれば送らない（送れないため）
    smtp_down = HealthReport(ts="t", checks=[CheckResult("smtp", False, "refused")])
    assert not notify_if_needed(CONFIG, tmp_path, smtp_down, send=send)
    assert len(sent) == 2


def test_check_tls_reports_days_and_failures() -> None:
    ok = check_tls("web.example.jp", 443, cert_days=lambda h, p: 30)
    assert ok == CheckResult("tls:web.example.jp", True, "証明書の残り 30 日", "")
    near = check_tls("web.example.jp", 8443, cert_days=lambda h, p: 3)
    assert near.name == "tls:web.example.jp:8443" and near.ok and near.warning

    def broken(h: str, p: int) -> int:
        raise ConnectionError("TLS でつながらない")
    bad = check_tls("web.example.jp", 443, cert_days=broken)
    assert not bad.ok and "つながらない" in bad.detail


def test_name_matches_wildcard_only_one_label() -> None:
    assert name_matches("judge.example.jp", "JUDGE.example.jp")
    assert name_matches("*.example.jp", "s330.example.jp")
    assert not name_matches("*.example.jp", "a.b.example.jp") and not name_matches("*.example.jp", "example.jp")
    assert not name_matches("other.example.jp", "judge.example.jp")
