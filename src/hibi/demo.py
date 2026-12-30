"""Demo data and a demo server for the Web UI (README "Try the Web UI with demo data").

Everything here is fictional: names, mail addresses (example.com / example.org / example.net), subjects, events and tasks.
It never reads ``~/.hibi`` or the network. The data is written straight into an empty home directory in the state the
real jobs would leave behind (cache tables, task log, health history), with dates relative to ``now`` so the pages
always look current. A tiny stand-in for kioku's HTTP API provides the "AI work" section of the today page.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from hibi import kioku
from hibi.calendar.collect import PROPOSAL_META_KEY
from hibi.secrets import write_secret
from hibi.store import Store

DEMO_MARKER = ".hibi-demo"
DEMO_TOKEN = "demo"
DEMO_PORT = 8841
DEMO_ACTOR_USER = "user"
MAIN_CALENDAR = "demo-main@example.com"
PROPOSAL_CALENDAR = "demo-proposal@example.com"
OWNER = "Dr. Demo <demo@example.com>"
HEALTH_DAYS = 14


class DemoError(Exception):
    """The target directory is not safe to fill with demo data."""


def _at(now: datetime, days: int = 0, hour: int = 0, minute: int = 0) -> datetime:
    return datetime.combine((now + timedelta(days=days)).date(), time(hour, minute), tzinfo=now.tzinfo)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


# --- task log (source of truth) -------------------------------------------------------------------------------

def _task_events(now: datetime) -> list[dict[str, Any]]:
    """Task operations, oldest first. Timestamps are chosen so every section of the today page has something."""
    events: list[dict[str, Any]] = []

    def ev(when: datetime, op: str, task_id: str, actor: str, fields: dict[str, Any] | None = None, reason: str = "") -> None:
        row: dict[str, Any] = {"ts": _iso(when), "op": op, "task_id": task_id, "actor": actor}
        if fields:
            row["fields"] = fields
        if reason:
            row["reason"] = reason
        events.append(row)

    def mail(kind: str, sender: str, subject: str, quote: str) -> dict[str, Any]:
        return {"type": "mail", "kind": kind, "from": sender, "subject": subject, "quote": quote}

    llm = "llm:extract-v1"
    # overdue: from an office notice, created three days ago
    ev(_at(now, -3, 9, 10), "create", "t-demo-0001", llm,
       {"title": "前期の成績の入力を確認する", "due": _at(now, -1).date().isoformat(), "importance": "high",
        "estimate_minutes": 30, "source": mail("deadline", "教務課", "【お知らせ】成績提出の締め切り",
                                              "締め切りまでに、すべての成績が入力されているか確認してください。")})
    # due today (now)
    ev(_at(now, -2, 10, 0), "create", "t-demo-0002", llm,
       {"title": "中間発表のスライドを共有する", "due": _at(now, 0).date().isoformat(), "importance": "high",
        "estimate_minutes": 60, "source": mail("reply", "黒田 美奈", "Re: 中間発表について",
                                              "今夜のリハーサルの前に、スライドを送っていただけますか。")})
    # tomorrow
    ev(_at(now, -1, 8, 0), "create", "t-demo-0003", DEMO_ACTOR_USER,
       {"title": "明日の卒論面談の配布資料を用意する", "due": _at(now, 1).date().isoformat(), "importance": "medium",
        "estimate_minutes": 30, "source": {"type": "manual"}})
    # within 10 days
    ev(_at(now, -1, 7, 30), "create", "t-demo-0004", llm,
       {"title": "カリキュラム委員会の資料を読む", "due": _at(now, 4).date().isoformat(), "importance": "medium", "estimate_minutes": 45,
        "source": mail("todo", "カリキュラム委員会", "【共有】来週の委員会の資料",
                       "委員会の前に、添付の資料に目を通してください。")})
    ev(_at(now, -1, 7, 40), "create", "t-demo-0005", llm,
       {"title": "ワークショップの出張申請を出す", "due": _at(now, 9).date().isoformat(), "importance": "low", "estimate_minutes": 20,
        "source": mail("deadline", "出張窓口", "冬のワークショップの出張申請について",
                       "申請は出発の 10 日前までにお出しください。")})
    # far away (shown only as a count) and a new task without a due date (created after the last briefing)
    ev(_at(now, -12, 11, 0), "create", "t-demo-0006", DEMO_ACTOR_USER,
       {"title": "研究費の中間報告を書く", "due": _at(now, 32).date().isoformat(), "importance": "medium",
        "estimate_minutes": 240, "source": {"type": "manual"}})
    ev(_at(now, 0, 5, 50), "create", "t-demo-0007", llm,
       {"title": "研修の受講報告を送る", "importance": "low",
        "source": mail("todo", "研修担当", "研修の受講報告のお願い",
                       "受講した方は、あとで短い報告をお送りください。")})
    # waiting
    ev(_at(now, -4, 15, 0), "create", "t-demo-0008", DEMO_ACTOR_USER,
       {"title": "共同研究の件で、星野さんの返事を待つ", "importance": "medium", "source": {"type": "manual"}})
    ev(_at(now, -4, 15, 1), "update", "t-demo-0008", DEMO_ACTOR_USER, {"status": "waiting"})
    # recurring: one past occurrence done, one coming up
    ev(_at(now, -9, 6, 0), "create", "t-demo-0009a", "rule",
       {"title": "週次の研究室レポートを確認する", "kind": "recurring", "template_id": "weekly-report", "due": _at(now, -6).date().isoformat(),
        "importance": "low", "source": {"type": "recurring", "template": "weekly-report"}})
    ev(_at(now, -6, 9, 0), "complete", "t-demo-0009a", DEMO_ACTOR_USER, reason="Web UI")
    ev(_at(now, -2, 6, 0), "create", "t-demo-0009b", "rule",
       {"title": "週次の研究室レポートを確認する", "kind": "recurring", "template_id": "weekly-report", "due": _at(now, 1).date().isoformat(),
        "importance": "low", "source": {"type": "recurring", "template": "weekly-report"}})
    # long-term with milestones
    ev(_at(now, -20, 10, 0), "create", "t-demo-0010", DEMO_ACTOR_USER,
       {"title": "オープンキャンパスの模擬講義を準備する", "kind": "long", "due": _at(now, 25).date().isoformat(), "importance": "medium",
        "source": {"type": "manual"}})
    for suffix, title, due, estimate in (("a", "スライドの骨子を作る", None, 90), ("b", "例題を 5 題作る", 10, 120),
                                         ("c", "研究室のメンバーとリハーサルする", 22, 60)):
        fields: dict[str, Any] = {"title": title, "parent_id": "t-demo-0010", "estimate_minutes": estimate, "source": {"type": "manual"}}
        if due:
            fields["due"] = _at(now, due).date().isoformat()
        ev(_at(now, -20, 10, 5), "create", f"t-demo-0010{suffix}", DEMO_ACTOR_USER, fields)
    ev(_at(now, -2, 16, 0), "complete", "t-demo-0010a", DEMO_ACTOR_USER, reason="Web UI")
    ev(_at(now, -2, 16, 1), "touch", "t-demo-0010", DEMO_ACTOR_USER)  # recent activity: not stalled
    # long-term, stale for 20 days (marked as stalled)
    ev(_at(now, -40, 10, 0), "create", "t-demo-0011", DEMO_ACTOR_USER,
       {"title": "講義のサイトを作り直す", "kind": "long", "importance": "low", "source": {"type": "manual"}})
    ev(_at(now, -20, 10, 0), "touch", "t-demo-0011", DEMO_ACTOR_USER)
    # snoozed until next week (hidden from the today page, listed under "隠しているもの" on the tasks page)
    ev(_at(now, -3, 12, 0), "create", "t-demo-0012", llm,
       {"title": "図書館の開館時間のアンケートに答える", "importance": "low",
        "source": mail("reply", "図書館", "アンケート：開館時間について", "短いアンケートにご回答ください。")})
    ev(_at(now, -1, 12, 0), "snooze", "t-demo-0012", DEMO_ACTOR_USER, {"until": _at(now, 6).date().isoformat()}, reason="Web UI")
    # closed tasks over the last weeks (feed the usage statistics on the health page)
    closed = (
        ("t-demo-0101", -26, llm, "complete", "user", "署名した書類を事務に返す"),
        ("t-demo-0102", -24, llm, "dismiss", "user", "ニュースレター登録のお知らせ"),
        ("t-demo-0103", -21, llm, "complete", "rule", "教室の予約の問い合わせに返信する"),
        ("t-demo-0104", -18, DEMO_ACTOR_USER, "complete", "user", "教科書の冊数を発注する"),
        ("t-demo-0105", -15, llm, "complete", "user", "試験の日程を TA に送る"),
        ("t-demo-0106", -12, llm, "dismiss", "user", "業者のウェビナーの案内"),
        ("t-demo-0107", -9, llm, "complete", "rule", "教員会議に出る"),
        ("t-demo-0108", -7, DEMO_ACTOR_USER, "complete", "user", "ゼミ室を予約する"),
        ("t-demo-0109", -5, llm, "complete", "user", "機材の貸出票を返す"),
        ("t-demo-0110", -3, llm, "cancel", "user", "前の依頼と重複"),
    )
    for task_id, offset, creator, op, closer, title in closed:
        fields = {"title": title, "importance": "medium", "source": {"type": "manual"} if creator == DEMO_ACTOR_USER
                  else mail("todo", "事務室", title, "対応をお願いします。")}
        ev(_at(now, offset - 1, 9, 0), "create", task_id, creator, fields)
        ev(_at(now, offset, 14, 0), op, task_id, closer if closer != "rule" else "rule", reason="Web UI" if closer == "user" else "auto")
    return sorted(events, key=lambda e: e["ts"])


def _write_task_log(home: Path, events: list[dict[str, Any]]) -> None:
    path = home / "task-events.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8") as fh:
        for event in events:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")


# --- cache (hibi.db) ------------------------------------------------------------------------------------------

def _message(now: datetime, uid: int, hours_ago: float, category: str, sender: str, address: str, subject: str, body: str = "",
             first_contact: bool = False, folder: str = "INBOX", kind: str = "inbox", reasons: str = "", self_sent: bool = False) -> dict[str, Any]:
    received = _iso(now - timedelta(hours=hours_ago))
    return {
        "account": "demo", "folder": folder, "folder_kind": kind, "uidvalidity": 1, "uid": uid, "message_id": f"<demo-{uid}@example.com>",
        "thread_key": f"demo-thread-{uid}", "from_addr": address, "from_name": sender, "to_addrs": "demo@example.com", "cc_addrs": "",
        "subject": subject, "sent_at": received, "received_at": received, "size": 2400 + uid, "flags": "",
        "category": category, "reasons": reasons, "self_sent": int(self_sent), "first_contact": int(first_contact),
        "body_text": body or None, "body_fetched_at": received if body else None, "created_at": received,
    }


def _fill_cache(store: Store, now: datetime) -> None:
    conn = store.conn
    messages = [
        _message(now, 101, 3, "correspondent", "黒田 美奈", "mina.kuroda@example.com", "Re: 中間発表について",
                 "今夜のリハーサルの前に、スライドを送っていただけますか。"),
        _message(now, 102, 5, "direct", "星野 健", "ken.sample@example.org", "共同研究のご相談",
                 "数値計算に関する共同研究についてご相談したく、来週お時間はありますか。", first_contact=True),
        _message(now, 103, 7, "cc", "カリキュラム委員会", "curriculum@example.com", "【共有】来週の委員会の資料",
                 "委員会の前に、添付の資料に目を通してください。"),
        _message(now, 104, 9, "notice", "教務課", "registrar@example.com", "【お知らせ】成績提出の締め切り",
                 "締め切りまでに、すべての成績が入力されているか確認してください。"),
        _message(now, 105, 10, "notice", "施設課", "facilities@example.com", "【お知らせ】金曜日のエレベーター点検"),
        _message(now, 106, 11, "direct", "研修担当", "staff-dev@example.com", "研修の受講報告のお願い",
                 "受講した方は、あとで短い報告をお送りください。"),
        _message(now, 107, 12, "bulk", "Example Journals", "alerts@example.net", "今週の目次"),
        _message(now, 108, 13, "bulk", "Example Shop", "news@example.net", "冬のセールが始まりました"),
        _message(now, 109, 14, "spam", "Prize Desk", "win@example.net", "当選のお知らせ", reasons="spam score 9.1",
                 folder="Junk", kind="junk"),
        _message(now, 110, 15, "suspect", "Example 大学 情報センター", "it-support@example.net", "パスワードの期限が今日までです",
                 reasons="表示名が組織名を名乗るが、ドメインが一致しない"),
        _message(now, 111, 20, "bounce", "Mail Delivery System", "mailer-daemon@example.com", "Undelivered Mail Returned to Sender"),
        _message(now, 112, 30, "correspondent", "黒田 美奈", "mina.kuroda@example.com", "中間発表の日程"),
    ]
    rowids: dict[int, int] = {}
    for row in messages:
        rowid = store.insert_message(row)
        rowids[int(row["uid"])] = int(rowid or 0)
    store.insert_bounce(rowids[111], {"original_message_id": "<demo-sent-1@example.com>", "original_from": "demo@example.com",
                                      "original_subject": "研究室見学の日程", "final_recipient": "visitor@example.net",
                                      "status": "5.1.1", "diagnostic": "mailbox unavailable"}, True)
    invite_start = _at(now, 3, 15)
    store.insert_invite(rowids[102], {"method": "REQUEST", "ical_uid": "demo-invite-1@example.org", "sequence": 0,
                                      "summary": "オンライン打ち合わせ（共同研究）", "start": _iso(invite_start),
                                      "end": _iso(invite_start + timedelta(hours=1)), "all_day": 0,
                                      "organizer": "星野 健", "location": "Online"})
    store.set_folder_state("demo", "INBOX", 1, 112)

    def event(calendar: str, event_id: str, summary: str, start: datetime, end: datetime, all_day: bool = False,
              transparency: str = "opaque", hibi_id: str | None = None) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO calendar_events (calendar_id, event_id, status, summary, start, end, all_day, transparency,"
            " ical_uid, hibi_id, updated, fetched_at) VALUES (?, ?, 'confirmed', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (calendar, event_id, summary, start.date().isoformat() if all_day else _iso(start),
             end.date().isoformat() if all_day else _iso(end), int(all_day), transparency, f"{event_id}@example.com", hibi_id,
             _iso(now), _iso(now)))

    event(MAIN_CALENDAR, "demo-ev-1", "ゼミ（3 年生）", _at(now, 0, 10, 30), _at(now, 0, 12))
    event(MAIN_CALENDAR, "demo-ev-2", "学科会議", _at(now, 0, 13), _at(now, 0, 14, 30))
    event(MAIN_CALENDAR, "demo-ev-3", "研究室ミーティング", _at(now, 0, 14), _at(now, 0, 15))  # overlaps the department meeting
    event(MAIN_CALENDAR, "demo-ev-4", "中間発表のリハーサル", _at(now, 0, 17, 30), _at(now, 0, 18, 30))
    event(MAIN_CALENDAR, "demo-ev-5", "オープンキャンパスの準備日", _at(now, 0), _at(now, 1), all_day=True, transparency="transparent")
    event(MAIN_CALENDAR, "demo-ev-6", "講義：線形代数 II（第 7 回）", _at(now, 1, 9), _at(now, 1, 10, 30))
    event(MAIN_CALENDAR, "demo-ev-7", "卒論面談", _at(now, 1, 16), _at(now, 1, 17))
    event(PROPOSAL_CALENDAR, "demo-ev-8", "作業：中間発表のスライドを共有する", _at(now, 0, 15, 30), _at(now, 0, 16, 30),
          hibi_id="demo-block-1")
    event(PROPOSAL_CALENDAR, "demo-ev-9", "作業：卒論面談の配布資料", _at(now, 1, 13), _at(now, 1, 13, 30), hibi_id="demo-block-2")
    store.set_meta(PROPOSAL_META_KEY, PROPOSAL_CALENDAR)

    # extraction results (counts feed the health page); items are fictional and mirror the demo tasks
    extractions = (
        ("demo-x-101", 1, [{"kind": "reply", "title": "スライドを共有する", "assignee": "me"}]),
        ("demo-x-102", 0, []), ("demo-x-103", 1, [{"kind": "todo", "title": "資料を読む", "assignee": "me"}]),
        ("demo-x-104", 1, [{"kind": "deadline", "title": "成績を確認する", "assignee": "me"}]),
        ("demo-x-106", 1, [{"kind": "todo", "title": "報告を送る", "assignee": "me"}]),
        ("demo-x-112", 0, []),
    )
    for key, kept, items in extractions:
        conn.execute("INSERT OR REPLACE INTO extractions (message_key, version, message_id, items, kept, seconds, error, created_at)"
                     " VALUES (?, 'v1', ?, ?, ?, 8.5, NULL, ?)", (key, f"<{key}@example.com>", json.dumps(items), kept, _iso(now)))
    conn.execute("INSERT OR REPLACE INTO extractions (message_key, version, message_id, items, kept, seconds, error, created_at)"
                 " VALUES ('demo-x-err', 'v1', NULL, NULL, 0, 30.0, 'Ollama がタイムアウトしました（デモ）', ?)", (_iso(now - timedelta(hours=9)),))

    # job runs: every 15 minutes for a few hours, one failure nine hours ago (shows up as a warning)
    for i in range(23, -1, -1):  # oldest first, so the newest run has the highest id
        started = now - timedelta(minutes=15 * i + 3)
        store.conn.execute("INSERT INTO runs (job, started_at, finished_at, ok, detail) VALUES ('collect', ?, ?, 1, ?)",
                           (_iso(started), _iso(started + timedelta(seconds=41)), f"mail +{(i * 7) % 4}, events 9, tasks +{1 if i % 9 == 0 else 0}"))
    failed = now - timedelta(hours=9)
    store.conn.execute("INSERT INTO runs (job, started_at, finished_at, ok, detail) VALUES ('collect', ?, ?, 0, ?)",
                       (_iso(failed), _iso(failed + timedelta(seconds=30)), "IMAP：接続がタイムアウトしました（デモ）"))
    brief = _at(now, 0, 6, 30)
    store.conn.execute("INSERT INTO runs (job, started_at, finished_at, ok, detail) VALUES ('brief', ?, ?, 1, 'sent')",
                       (_iso(brief), _iso(brief + timedelta(seconds=5))))
    yesterday_brief = _iso(_at(now, -1, 6, 30))
    store.mark_briefing((now - timedelta(days=1)).date().isoformat(), "<demo-briefing@example.com>")
    store.conn.execute("UPDATE briefings SET sent_at = ?", (yesterday_brief,))  # the "new" sections start from here

    # related kioku conversations attached to two tasks (the links point at kioku's session pages)
    store.put_related("t-demo-0002", "slides midterm", [
        {"session_id": "demo-cc-0003", "title": "中間発表のスライドの構成を考える", "one_line": "スライド 5 枚と時間配分を決めた。",
         "started_at": _at(now, -6).date().isoformat()},
        {"session_id": "demo-cc-0001", "title": "報告書の図のスクリプトを直す", "one_line": "図をすべて 1 つのスクリプトから作り直した。",
         "started_at": _at(now, -15).date().isoformat()}], _iso(now))
    store.put_related("t-demo-0004", "curriculum committee", [
        {"session_id": "demo-cc-0002", "title": "カリキュラム変更案を要約する", "one_line": "変更案 3 点を整理した。",
         "started_at": _at(now, -10).date().isoformat()}], _iso(now))
    store.conn.commit()


def _write_health_history(home: Path, now: datetime) -> None:
    """Fourteen daily checks at 06:15; one day has a certificate warning, one an SMTP failure."""
    lines = []
    for offset in range(HEALTH_DAYS, 0, -1):
        ts = _at(now, -offset, 6, 15)
        checks = [
            {"name": "imap:demo", "ok": True, "detail": "ログイン成功、受信箱 312 通", "warning": ""},
            {"name": "smtp:briefing", "ok": True, "detail": "STARTTLS 成功（送信なし）", "warning": ""},
            {"name": "calendar:demo-main@example.com", "ok": True, "detail": "1 日先までの予定 7 件", "warning": ""},
            {"name": "backup", "ok": True, "detail": "最新のバックアップは 1 時間前", "warning": ""},
        ]
        if offset == 9:
            checks[1] = {"name": "smtp:briefing", "ok": False, "detail": "接続を拒否されました（デモ）", "warning": ""}
        if offset in (5, 4):
            checks[0]["warning"] = "証明書の期限まで 18 日"
        lines.append({"ts": _iso(ts), "ok": all(c["ok"] for c in checks), "checks": checks})
    fd = os.open(home / "health.jsonl", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8") as fh:
        for line in lines:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")


def build_demo_home(home: Path, now: datetime | None = None) -> Path:
    """Fill ``home`` (missing or empty) with fictional data. Refuses a directory that already has files."""
    now = now or datetime.now().astimezone()
    home = home.expanduser()
    if home.exists() and any(home.iterdir()):
        raise DemoError(f"{home} is not empty; demo data is only written into a new or empty directory")
    from hibi.config import hibi_home

    if home.resolve() == hibi_home().resolve():
        raise DemoError("refusing to write demo data into the real hibi home")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    store = Store.open(home)
    try:
        _fill_cache(store, now)
    finally:
        store.close()
    _write_task_log(home, _task_events(now))
    _write_health_history(home, now)
    write_secret(home, kioku.TOKEN_SECRET, "demo-kioku-token")  # turns on the "AI work" section; the stand-in below answers it
    (home / DEMO_MARKER).write_text("fictional demo data\n", encoding="utf-8")
    return home


# --- stand-in for kioku's HTTP API ----------------------------------------------------------------------------

def _ai_days(now: datetime) -> list[dict[str, Any]]:
    def key(n: int) -> str:
        return f"{n:032x}"

    yesterday = (now - timedelta(days=1)).date()
    return [
        {"day": yesterday.isoformat(), "sessions": 7, "excluded": 4,
         "done": [{"theme": "lab-notes", "text": "図のスクリプトを 1 つのフォルダにまとめ、図をすべて作り直した"},
                  {"theme": "midterm-slides", "text": "スライド 5 枚の骨子と時間配分を下書きした"}],
         "pending": [{"key": key(1), "theme": "midterm-slides", "text": "黒田さんのデータ表が届くまで、グラフを仕上げられない", "flags": []}],
         "decisions": [{"key": key(2), "theme": "lab-notes", "text": "生データは git に入れず、スクリプトだけを置く", "flags": []},
                       {"key": key(3), "theme": "course-site", "text": "講義ノートは CMS ではなく、素の HTML で公開する",
                        "flags": ["conflict:demo"]}],
         "backlog": {"open": 23, "days": 14}},
        {"day": (yesterday - timedelta(days=1)).isoformat(), "sessions": 3, "excluded": 2,
         "done": [{"theme": "grading", "text": "成績の表を名簿と突き合わせた"}],
         "pending": [{"key": key(4), "theme": "grading", "text": "試験の点数が未入力の学生が 2 人いる", "flags": []}],
         "decisions": [], "backlog": {"open": 21, "days": 14}},
    ]


class _KiokuStub(BaseHTTPRequestHandler):
    """Answers the three kioku endpoints hibi uses. Corrections are accepted and forgotten."""

    def _json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if url.path == "/v1/daily":
            days = int((query.get("days") or ["1"])[0])
            self._json({"days": _ai_days(datetime.now().astimezone())[:days]})
        elif url.path == "/v1/search":
            self._json({"sessions": []})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self._json({"ok": True}) if urlsplit(self.path).path == "/v1/corrections" else self._json({"error": "not found"}, 404)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def start_kioku_stub() -> ThreadingHTTPServer:
    """Start the stand-in on an ephemeral loopback port and point hibi at it (HIBI_KIOKU_URL)."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _KiokuStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ[kioku.URL_ENV] = f"http://127.0.0.1:{server.server_address[1]}"
    return server


def serve_demo(home: Path | None = None, port: int = DEMO_PORT) -> None:
    """Build demo data (in a temporary directory unless ``home`` is given) and serve the Web UI on 127.0.0.1."""
    import shutil

    import uvicorn

    from hibi.web import build_app

    temp = None
    if home is None:
        temp = Path(tempfile.mkdtemp(prefix="hibi-demo-"))
        home = temp / "home"
    build_demo_home(home)
    stub = start_kioku_stub()
    print(f"hibi demo: http://127.0.0.1:{port}/ui/today  (login token: {DEMO_TOKEN})")
    print(f"demo home: {home}  (all data is fictional; the real ~/.hibi is not touched)")
    try:
        app = build_app(home, token=DEMO_TOKEN, allowed_users=set())
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", proxy_headers=False)
    finally:
        stub.shutdown()
        if temp is not None:
            shutil.rmtree(temp, ignore_errors=True)
