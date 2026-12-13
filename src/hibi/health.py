"""毎日の点検（段階 P0 の終わりの条件「自動実行で 7 日続けて取れる」、design.md §12・§13）。

IMAP・SMTP・カレンダーにつながるかと、証明書の残りの日数を確かめ、結果を `~/.hibi/health.jsonl` に追記する。
失敗や証明書の期限が近いときは、ブリーフィングと同じ経路（SMTP、自分宛て）で知らせる。
出力は件数と可否だけにし、件名・アドレス・本文は出さない。
"""
from __future__ import annotations

import json
import os
import smtplib
import socket
import ssl
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from hibi.config import AppConfig, BriefingConfig, MailAccount
from hibi.mail.imap_ro import ReadOnlyImap
from hibi.mail.smtp_self import DEFAULT_TIMEOUT_SECONDS, build_message, send_to_self
from hibi.secrets import read_secret

HEALTH_FILE_NAME = "health.jsonl"
CERT_WARN_DAYS = 7
STREAK_GOAL_DAYS = 7
CALENDAR_LOOKAHEAD_DAYS = 1
_CERT_TIME_FORMAT = "%b %d %H:%M:%S %Y %Z"


@dataclass
class CheckResult:
    """1 つの点検の結果。`detail` には件数・可否だけを書く。"""

    name: str
    ok: bool
    detail: str = ""
    warning: str = ""


@dataclass
class HealthReport:
    ts: str
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def warnings(self) -> list[str]:
        return [f"{c.name}: {c.warning}" for c in self.checks if c.warning]

    def to_dict(self) -> dict[str, Any]:
        return {"ts": self.ts, "ok": self.ok, "checks": [asdict(c) for c in self.checks]}


def cert_days_left(cert: dict[str, Any], now: datetime | None = None) -> int:
    """`getpeercert()` の `notAfter` から、期限までの日数を返す。"""
    not_after = datetime.strptime(str(cert["notAfter"]), _CERT_TIME_FORMAT).replace(tzinfo=timezone.utc)
    return (not_after - (now or datetime.now(timezone.utc))).days


def _cert_warning(days: int) -> str:
    return f"証明書の期限まで {days} 日" if days < CERT_WARN_DAYS else ""


def tls_cert_days(host: str, port: int, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> int:
    """TLS で直接つなぎ（IMAPS など）、検証した証明書の残りの日数を返す。"""
    context = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as raw, context.wrap_socket(raw, server_hostname=host) as tls:
        return cert_days_left(tls.getpeercert() or {})


def check_imap(
    acct: MailAccount,
    home: Path,
    connect: Callable[[str, int], ReadOnlyImap] = ReadOnlyImap.connect,
    cert_days: Callable[[str, int], int] = tls_cert_days,
) -> CheckResult:
    """ログインして受信箱を読み取り専用で開けるか。"""
    name = f"imap:{acct.id}"
    try:
        imap = connect(acct.imap_host, acct.imap_port)
        try:
            imap.login(acct.username, read_secret(home, acct.secret_name))
            info = imap.examine("INBOX")
        finally:
            imap.logout()
        # 証明書を見張らない口座でも、接続のときの検証はする（期限が切れれば上のログインで失敗する）
        if not acct.cert_watch:
            return CheckResult(name, True, f"受信箱 {info.exists} 通（証明書の期限は見張らない）")
        days = cert_days(acct.imap_host, acct.imap_port)
    except Exception as exc:  # noqa: BLE001 点検はどの失敗も記録して続ける
        return CheckResult(name, False, f"{type(exc).__name__}: {exc}")
    return CheckResult(name, True, f"受信箱 {info.exists} 通、証明書の残り {days} 日", _cert_warning(days))


def check_smtp(cfg: BriefingConfig, smtp_factory: Callable[..., smtplib.SMTP] = smtplib.SMTP) -> CheckResult:
    """SMTP につながり、STARTTLS できるか（送らない）。"""
    name = "smtp"
    try:
        with smtp_factory(cfg.smtp_host, cfg.smtp_port, local_hostname=socket.getfqdn(), timeout=DEFAULT_TIMEOUT_SECONDS) as smtp:
            smtp.ehlo()
            if not cfg.starttls:
                smtp.noop()
                return CheckResult(name, True, "接続できる（STARTTLS なしの設定）")
            if not smtp.has_extn("starttls"):
                return CheckResult(name, False, "STARTTLS がない")
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
            cert = smtp.sock.getpeercert() if smtp.sock is not None else None  # type: ignore[union-attr]
            smtp.noop()
    except Exception as exc:  # noqa: BLE001
        return CheckResult(name, False, f"{type(exc).__name__}: {exc}")
    if not cert:
        return CheckResult(name, True, "STARTTLS できる")
    days = cert_days_left(cert)
    return CheckResult(name, True, f"STARTTLS できる、証明書の残り {days} 日", _cert_warning(days))


def check_calendar(config: AppConfig, home: Path, calendar_factory: Callable[[Path], Any] | None = None) -> list[CheckResult]:
    """共有されたカレンダーを読めるかと、提案用のカレンダーがあるか。"""
    if config.calendar is None:
        return []
    from hibi.calendar.gcal import GoogleCalendar, session_from_secret

    try:
        cal = calendar_factory(home) if calendar_factory else GoogleCalendar(session_from_secret(home))
    except Exception as exc:  # noqa: BLE001
        return [CheckResult("calendar", False, f"{type(exc).__name__}: {exc}")]
    results = []
    now = datetime.now().astimezone()
    for calendar_id in config.calendar.read:
        name = f"calendar:{calendar_id.split('@')[0][:12]}"
        try:
            events = cal.list_events(calendar_id, now, now + timedelta(days=CALENDAR_LOOKAHEAD_DAYS))
        except Exception as exc:  # noqa: BLE001
            results.append(CheckResult(name, False, f"{type(exc).__name__}: {exc}"))
            continue
        results.append(CheckResult(name, True, f"今後 {CALENDAR_LOOKAHEAD_DAYS} 日の予定 {len(events)} 件"))
    try:
        found = cal.find_proposal_calendar() is not None
        results.append(CheckResult("calendar:proposal", found, "ある" if found else "提案用のカレンダーが見つからない"))
    except Exception as exc:  # noqa: BLE001
        results.append(CheckResult("calendar:proposal", False, f"{type(exc).__name__}: {exc}"))
    return results


COLLECT_STALE_MINUTES = 60


def check_collect(home: Path, now: datetime | None = None) -> CheckResult | None:
    """取り込み（org.hibi.collect）が 1 時間以内に成功しているか。まだ一度も動いていなければ点検しない。"""
    from hibi.store import DB_FILE_NAME, Store

    if not (home / DB_FILE_NAME).exists():
        return None
    store = Store.open(home)
    try:
        last = store.last_success("collect")
    finally:
        store.close()
    if last is None:
        return CheckResult("collect", False, "取り込みが一度も成功していない")
    age = (now or datetime.now().astimezone()) - datetime.fromisoformat(last)
    minutes = int(age.total_seconds() // 60)
    return CheckResult("collect", minutes <= COLLECT_STALE_MINUTES, f"最後の成功は {minutes} 分前")


def run_checks(config: AppConfig, home: Path) -> HealthReport:
    report = HealthReport(ts=datetime.now().astimezone().isoformat(timespec="seconds"))
    for acct in config.mail:
        report.checks.append(check_imap(acct, home))
    if config.briefing is not None:
        report.checks.append(check_smtp(config.briefing))
    report.checks.extend(check_calendar(config, home))
    collect = check_collect(home)
    if collect is not None:
        report.checks.append(collect)
    report.checks.append(check_backup(config, home))
    places = check_places(home)
    if places is not None:
        report.checks.append(places)
    return report


def check_places(home: Path) -> CheckResult | None:
    """places.toml が読めるか（壊れていると出る時刻・着いたの知らせが黙って止まるので）。無ければ点検しない。"""
    from hibi.places import PLACES_FILE_NAME, PlacesError, load_places

    if not (home / PLACES_FILE_NAME).exists():
        return None
    try:
        cfg = load_places(home)
    except PlacesError as exc:
        return CheckResult("places", False, str(exc)[:200])
    return CheckResult("places", True, f"場所 {len(cfg.places)}・移動時間 {len(cfg.travel)}")


def check_backup(config: AppConfig, home: Path) -> CheckResult:
    """最新のバックアップが古すぎないか（バックアップが止まっても気づけるように）。"""
    from hibi import backup

    dest = Path(config.backup.dest).expanduser() if config.backup.dest else backup.default_dest(home)
    age = backup.latest_age_hours(dest, datetime.now().astimezone())
    if age is None:
        return CheckResult("backup", False, "バックアップがありません")
    if age > backup.MAX_STALE_HOURS:
        return CheckResult("backup", False, f"最新のバックアップが {age:.0f} 時間前（止まっている？）")
    return CheckResult("backup", True, f"最新は {age:.0f} 時間前")


def append_report(home: Path, report: HealthReport) -> Path:
    path = home / HEALTH_FILE_NAME
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with open(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(report.to_dict(), ensure_ascii=False) + "\n")
    return path


def read_history(home: Path) -> list[dict[str, Any]]:
    path = home / HEALTH_FILE_NAME
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def daily_status(records: list[dict[str, Any]]) -> dict[date, bool]:
    """日ごとの可否。同じ日に何回か動いたら、最後の結果を使う。"""
    by_day: dict[date, bool] = {}
    for rec in records:
        by_day[datetime.fromisoformat(rec["ts"]).date()] = bool(rec["ok"])
    return by_day


def streak(by_day: dict[date, bool], today: date) -> int:
    """今日（無ければ昨日）から遡って、点検が成功し続けた日数。抜けた日があれば途切れる。"""
    day = today if today in by_day else today - timedelta(days=1)
    count = 0
    while by_day.get(day):
        count += 1
        day -= timedelta(days=1)
    return count


def notify_if_needed(config: AppConfig, home: Path, report: HealthReport, send: Callable[..., None] = send_to_self) -> bool:
    """失敗か警告があれば自分宛てに知らせる。SMTP の点検が失敗していれば送らない（送れないため）。送ったら True。"""
    if config.briefing is None or (report.ok and not report.warnings):
        return False
    if any(c.name == "smtp" and not c.ok for c in report.checks):
        return False
    failed = [c for c in report.checks if not c.ok]
    subject = f"[hibi] 点検: {'失敗 ' + str(len(failed)) + ' 件' if failed else '警告'}"
    lines = [f"{report.ts} の点検の結果です。", ""]
    lines += [f"× {c.name}: {c.detail}" for c in failed]
    lines += [f"! {w}" for w in report.warnings]
    lines += ["", "記録: ~/.hibi/health.jsonl（hibi health --status で直近を見られる）"]
    send(config.briefing, build_message(config.briefing, subject=subject, text="\n".join(lines) + "\n"), home)
    return True
