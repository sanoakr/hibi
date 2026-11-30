"""朝のブリーフィング（design.md §9、段階 P1：予定と新着の一覧。LLM はまだ使わない）。

並び（P1 で出せるもの）:
1. 警告（取り込みの失敗、なりすましの疑い）
2. 今日から 3 日分（今日・明日・明後日）の予定（共有したカレンダーと提案用のカレンダー、重複予約）
3. カレンダーにまだ無い会議の招待
4. 前回のブリーフィングからの新着（やり取りのある相手・自分が To / Cc。返信済みと迷惑メールは除く）
5. 組織の通知（件名だけ）と、捨てたメールの件数
6. 前日の AI との作業（kioku の日ごとのまとめ。hibi/kioku.py。kioku のトークンがあるときだけ）

同じメールが複数のアカウントに届いていても（別のアカウントからの転送など）、Message-ID で 1 通にまとめる。
"""
from __future__ import annotations

import html
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from hibi.kioku import AiDay
from hibi.mail.classify import ATTENTION_CATEGORIES
from hibi.store import Store
from hibi.tasks.model import IMPORTANCE_LABELS, KIND_MARKS, URGENCY_LABELS, Task, sort_key, urgency

NEW_MAIL_LIMIT = 30
NOTICE_LIMIT = 10
SUSPECT_LIMIT = 5
DEFAULT_LOOKBACK_HOURS = 24
_WEEKDAYS = "月火水木金土日"
RECURRING_LOOKAHEAD_DAYS = 7
# 予定を出す日数（今日から）
EVENT_DAYS = 3
_RELATIVE_DAYS = ("今日", "明日", "明後日")
# 緊急度の色（design.md §6.3）。色だけに頼らず、文字の印も付ける
URGENCY_COLORS = {"overdue": "#c62828", "now": "#ef6c00", "near": "#f9a825", "week": "#1565c0", "later": "#757575", "none": "#bdbdbd"}

# 節の行：文字列か、（文字列, 緊急度）。緊急度があれば HTML で色を付ける
Line = str | tuple[str, str]


def day_label(day: date) -> str:
    return f"{day.month}/{day.day}（{_WEEKDAYS[day.weekday()]}）"


def relative_day(day: date, today: date) -> str:
    """今日からの日の呼び名（今日・明日・明後日）。それより先は空。"""
    offset = (day - today).days
    return _RELATIVE_DAYS[offset] if 0 <= offset < len(_RELATIVE_DAYS) else ""


def _parse_when(value: str, tz: Any) -> tuple[datetime, bool]:
    """写しの開始・終了を datetime にする。終日（日付だけ）は 0 時にする。"""
    if "T" not in value:
        return datetime.combine(date.fromisoformat(value), time(0), tzinfo=tz), True
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)).astimezone(tz), False


@dataclass(frozen=True)
class EventLine:
    start: datetime
    end: datetime
    all_day: bool
    summary: str
    proposal: bool
    free: bool

    def label(self) -> str:
        when = "終日" if self.all_day else f"{self.start:%H:%M}–{self.end:%H:%M}"
        tag = "［提案］" if self.proposal else ""
        return f"{when} {tag}{self.summary or '（件名なし）'}"


@dataclass(frozen=True)
class MailLine:
    received_at: datetime
    sender: str
    subject: str
    category: str
    first_contact: bool

    def label(self) -> str:
        marks = []
        if self.category == "cc":
            marks.append("CC")
        if self.first_contact:
            marks.append("初めての相手")
        tag = f"［{'・'.join(marks)}］" if marks else ""
        return f"{self.received_at:%m/%d %H:%M} {self.sender} — {tag}{self.subject or '（件名なし）'}"


@dataclass
class Briefing:
    day: date
    since: datetime
    warnings: list[str] = field(default_factory=list)
    events: dict[date, list[EventLine]] = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)
    invites: list[str] = field(default_factory=list)
    new_mail: list[MailLine] = field(default_factory=list)
    new_mail_more: int = 0
    undelivered: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    notices_more: int = 0
    dropped: dict[str, int] = field(default_factory=dict)
    tasks_urgent: list[tuple[str, str]] = field(default_factory=list)
    tasks_week: list[tuple[str, str]] = field(default_factory=list)
    tasks_recurring: list[tuple[str, str]] = field(default_factory=list)
    tasks_long: list[tuple[str, str]] = field(default_factory=list)
    tasks_waiting: list[tuple[str, str]] = field(default_factory=list)
    tasks_new: list[tuple[str, str]] = field(default_factory=list)
    tasks_other: int = 0
    ai_days: list[AiDay] = field(default_factory=list)  # kioku の日ごとのまとめ（新しい順）
    ai_note: str = ""  # kioku に届かなかったときの一言

    @property
    def subject(self) -> str:
        return f"[hibi] {day_label(self.day)}のブリーフィング"


def _events(store: Store, day: date, proposal_ids: set[str], tz: Any) -> list[EventLine]:
    start = datetime.combine(day, time(0), tzinfo=tz)
    end = start + timedelta(days=1)
    lines = []
    # 写しの文字列は ISO 形式なので、粗く絞ってから datetime で確かめる
    rows = store.conn.execute(
        "SELECT * FROM calendar_events WHERE start < ? AND end > ?", ((end + timedelta(days=1)).isoformat(), (start - timedelta(days=1)).isoformat())
    )
    for row in rows:
        s, all_day = _parse_when(row["start"], tz)
        e, _ = _parse_when(row["end"], tz)
        if not (s < end and e > start):
            continue
        lines.append(
            EventLine(s, e, all_day, row["summary"] or "", row["calendar_id"] in proposal_ids, row["transparency"] == "transparent")
        )
    return sorted(lines, key=lambda x: (not x.all_day, x.start, x.summary))


def _conflicts(lines: list[EventLine]) -> list[str]:
    timed = [x for x in lines if not x.all_day and not x.free and not x.proposal]
    found = []
    for i, a in enumerate(timed):
        for b in timed[i + 1 :]:
            if b.start < a.end and a.start < b.end:
                found.append(f"{a.start:%H:%M} {a.summary} と {b.start:%H:%M} {b.summary}")
    return found


def _invites(store: Store, now: datetime, tz: Any) -> list[str]:
    on_calendar = {r["ical_uid"] for r in store.conn.execute("SELECT ical_uid FROM calendar_events WHERE ical_uid IS NOT NULL")}
    latest: dict[str, sqlite3.Row] = {}
    for row in store.conn.execute("SELECT * FROM invites WHERE method = 'REQUEST'"):
        key = row["ical_uid"] or f"row{row['id']}"
        if key not in latest or (row["sequence"] or 0) > (latest[key]["sequence"] or 0):
            latest[key] = row
    lines = []
    for key, row in sorted(latest.items(), key=lambda kv: kv[1]["start"]):
        start, all_day = _parse_when(row["start"], tz)
        if start < now or key in on_calendar:
            continue
        when = f"{day_label(start.date())}" + ("" if all_day else f" {start:%H:%M}")
        lines.append(f"{when} {row['summary'] or '（件名なし）'}（{row['organizer'] or '主催者不明'}）")
    return lines


def _sender(row: sqlite3.Row) -> str:
    return row["from_name"] or row["from_addr"] or "（差出人不明）"


def task_label(task: Task, now: datetime, children: list[Task] | None = None) -> str:
    level = urgency(task, now)
    marks = [KIND_MARKS.get(task.kind, "●"), f"［{URGENCY_LABELS[level]}］"]
    if task.importance == "high":
        marks.append("［重要］")
    if task.status == "waiting":
        marks.append("［待］")
    if task.stale(now):
        marks.append("［滞］")
    due = f"（期限 {task.due.replace('T', ' ')}）" if task.due else ""
    text = f"{' '.join(marks)} {task.title}{due}"
    if children is not None:
        open_children = sorted((c for c in children if c.is_open), key=lambda c: sort_key(c, now))
        done = sum(1 for c in children if c.status == "done")
        if children:
            text += f" 進み {done}/{len(children)}"
        if open_children:
            text += f"、次の一手: {open_children[0].title}"
    return text


def _source_note(task: Task) -> str:
    """メールから作ったタスクの出どころ（差出人と件名）。"""
    src = task.source
    if src.get("type") != "mail":
        return ""
    return f" ← {src.get('from') or ''}「{src.get('subject') or ''}」"


TASK_GROUPS = ("urgent", "week", "recurring", "long", "waiting", "new", "other")


def group_tasks(tasks: dict[str, Task], now: datetime, since: datetime) -> tuple[dict[str, list[Task]], dict[str, list[Task]]]:
    """開いたタスクを欄に分ける（ブリーフィングと Web UI で共通）。戻り値は（欄ごとのタスク, 親ごとの子タスク）。"""
    groups: dict[str, list[Task]] = {g: [] for g in TASK_GROUPS}
    children: dict[str, list[Task]] = {}
    for t in tasks.values():
        if t.parent_id:
            children.setdefault(t.parent_id, []).append(t)
    visible = [t for t in tasks.values() if t.is_open and not t.snoozed(now)]
    for task in sorted(visible, key=lambda t: sort_key(t, now)):
        if task.parent_id:
            continue  # 子タスクは親の「次の一手」として出す
        level = urgency(task, now)
        is_new = bool(task.created_at) and datetime.fromisoformat(task.created_at) >= since
        if task.status == "waiting":
            groups["waiting"].append(task)
        elif task.kind == "recurring":
            due = task.due_at(now.tzinfo)
            if due is None or due <= now + timedelta(days=RECURRING_LOOKAHEAD_DAYS):
                groups["recurring"].append(task)
        elif task.kind == "long":
            groups["long"].append(task)
        elif level in ("overdue", "now"):
            groups["urgent"].append(task)
        elif level in ("near", "week"):
            groups["week"].append(task)
        elif is_new:
            # 期限の無い・先のタスクでも、前回のブリーフィング以降に作られたものは出す（design.md §9 の「新しい要対応」）
            groups["new"].append(task)
        else:
            groups["other"].append(task)
    return groups, children


def _add_tasks(b: Briefing, tasks: dict[str, Task], now: datetime) -> None:
    groups, children = group_tasks(tasks, now, b.since)

    def entries(group: str) -> list[tuple[str, str]]:
        return [
            (task_label(t, now, children.get(t.id) if t.kind == "long" else None) + _source_note(t), urgency(t, now))
            for t in groups[group]
        ]

    b.tasks_urgent, b.tasks_week, b.tasks_recurring = entries("urgent"), entries("week"), entries("recurring")
    b.tasks_long, b.tasks_waiting, b.tasks_new = entries("long"), entries("waiting"), entries("new")
    b.tasks_other = len(groups["other"])


def build_briefing(store: Store, proposal_ids: set[str], now: datetime | None = None, tasks: dict[str, Task] | None = None,
                   ai_days: list[AiDay] | None = None, ai_note: str = "") -> Briefing:
    """ai_days・ai_note は呼び出し側が kioku から読んだもの（hibi.kioku.load）。ここでは外に問い合わせない。"""
    now = now or datetime.now().astimezone()
    tz = now.tzinfo
    last = store.last_briefing_at()
    since = datetime.fromisoformat(last) if last else now - timedelta(hours=DEFAULT_LOOKBACK_HOURS)
    b = Briefing(day=now.date(), since=since, ai_days=list(ai_days or []), ai_note=ai_note)

    # 1. 警告
    for row in store.recent_failures("collect", (now - timedelta(hours=DEFAULT_LOOKBACK_HOURS)).isoformat()):
        b.warnings.append(f"取り込みの失敗 {row['started_at'][11:16]}: {row['detail']}")
    last_ok = store.last_success("collect")
    if last_ok is None or datetime.fromisoformat(last_ok) < now - timedelta(hours=1):
        b.warnings.append(f"取り込みが 1 時間以上成功していません（最後の成功: {last_ok or 'なし'}）")
    dropped_ids = store.message_ids_in(("spam", "suspect"))
    seen_ids: set[str] = set()
    suspects = store.conn.execute(
        "SELECT * FROM messages WHERE folder_kind = 'inbox' AND category = 'suspect' AND received_at >= ? ORDER BY received_at",
        (since.isoformat(),),
    ).fetchall()
    for row in suspects[:SUSPECT_LIMIT]:
        b.warnings.append(f"なりすましの疑い（{row['reasons']}）: {_sender(row)} <{row['from_addr']}> — {row['subject']}")

    if tasks:
        _add_tasks(b, tasks, now)

    # 2. 予定
    for offset in range(EVENT_DAYS):
        day = b.day + timedelta(days=offset)
        b.events[day] = _events(store, day, proposal_ids, tz)
    b.conflicts = _conflicts(b.events[b.day])

    # 3. 招待
    b.invites = _invites(store, now, tz)

    # 4. 新着
    replied = store.replied_message_ids()
    cats = tuple(sorted(ATTENTION_CATEGORIES))
    rows = store.conn.execute(
        f"SELECT * FROM messages WHERE folder_kind = 'inbox' AND received_at >= ? AND category IN ({', '.join('?' for _ in cats)}) "
        "ORDER BY received_at",
        (since.isoformat(), *cats),
    ).fetchall()
    mail: list[MailLine] = []
    for row in rows:
        mid = row["message_id"]
        if mid and (mid in seen_ids or mid in dropped_ids or mid in replied):
            continue
        if mid:
            seen_ids.add(mid)
        received, _ = _parse_when(row["received_at"], tz)
        mail.append(MailLine(received, _sender(row), row["subject"] or "", row["category"], bool(row["first_contact"])))
    b.new_mail, b.new_mail_more = mail[:NEW_MAIL_LIMIT], max(0, len(mail) - NEW_MAIL_LIMIT)

    # 4b. 自分の送信が届かなかったもの
    for row in store.conn.execute(
        "SELECT b.*, m.received_at FROM bounces b JOIN messages m ON m.id = b.message_rowid "
        "WHERE b.self_sent = 1 AND m.received_at >= ? ORDER BY m.received_at",
        (since.isoformat(),),
    ):
        b.undelivered.append(
            f"{row['final_recipient'] or '宛先不明'} — {row['original_subject'] or '（件名なし）'}（{row['status'] or ''} {row['diagnostic'] or ''}）".strip()
        )

    # 5. 組織の通知と、捨てたメール
    notices: list[str] = []
    noticed: set[str] = set()
    for row in store.conn.execute(
        "SELECT * FROM messages WHERE folder_kind = 'inbox' AND category = 'notice' AND received_at >= ? ORDER BY received_at",
        (since.isoformat(),),
    ):
        mid = row["message_id"]
        if mid and (mid in noticed or mid in dropped_ids):
            continue
        if mid:
            noticed.add(mid)
        notices.append(f"{_sender(row)} — {row['subject'] or '（件名なし）'}")
    b.notices, b.notices_more = notices[:NOTICE_LIMIT], max(0, len(notices) - NOTICE_LIMIT)
    for row in store.conn.execute(
        "SELECT category, COUNT(DISTINCT COALESCE(message_id, id)) AS n FROM messages "
        "WHERE folder_kind IN ('inbox', 'junk') AND received_at >= ? AND category IN ('spam', 'suspect', 'bulk', 'bounce') GROUP BY category",
        (since.isoformat(),),
    ):
        b.dropped[row["category"]] = row["n"]
    return b


FOOTER = "hibi（段階 P2）"
_DROPPED_LABELS = {"spam": "迷惑メール", "suspect": "なりすましの疑い", "bulk": "一斉送信・自動通知", "bounce": "配送エラーの通知"}


def _sections(b: Briefing) -> list[tuple[str, list[Line]]]:
    sections: list[tuple[str, list[Line]]] = []
    if b.warnings:
        sections.append(("警告", list(b.warnings)))
    for day, lines in b.events.items():
        title = f"{relative_day(day, b.day)}の予定 {day_label(day)}"
        body = [x.label() for x in lines] or ["予定なし"]
        if day == b.day and b.conflicts:
            body += [f"重複: {c}" for c in b.conflicts]
        sections.append((title, body))
    if b.tasks_urgent:
        sections.append(("期限切れと今すぐのタスク", list(b.tasks_urgent)))
    if b.tasks_week:
        sections.append(("今週のタスク", list(b.tasks_week)))
    if b.tasks_recurring:
        sections.append(("周期タスクの今週の回", list(b.tasks_recurring)))
    if b.tasks_long:
        sections.append(("長期タスクの次の一手", list(b.tasks_long)))
    if b.tasks_waiting:
        sections.append(("待ち", list(b.tasks_waiting)))
    if b.tasks_new:
        sections.append(("新しいタスク（期限なし・先のもの）", list(b.tasks_new)))
    if b.tasks_other:
        sections.append(("そのほかの開いたタスク", [f"{b.tasks_other} 件（hibi task list で見られる）"]))
    sections.extend(ai_sections(b))
    if b.invites:
        sections.append(("カレンダーにまだ無い招待", list(b.invites)))
    mail = [x.label() for x in b.new_mail] or ["なし"]
    if b.new_mail_more:
        mail.append(f"ほか {b.new_mail_more} 通")
    sections.append((f"新着（{b.since:%m/%d %H:%M} 以降、返信済みを除く）", mail))
    if b.undelivered:
        sections.append(("送れなかったメール", b.undelivered))
    if b.notices:
        sections.append(("組織の通知", b.notices + ([f"ほか {b.notices_more} 通"] if b.notices_more else [])))
    if b.dropped:
        sections.append(("捨てたメール", ["、".join(f"{_DROPPED_LABELS.get(k, k)} {v} 通" for k, v in sorted(b.dropped.items()))]))
    return sections


CONFLICT_NOTE = "（食い違いの可能性）"


def ai_day_title(d: AiDay) -> str:
    excluded = f"、定時巡回など {d.excluded} 件は除く" if d.excluded else ""
    return f"AI との作業 {day_label(d.day)}（会話 {d.sessions} 件{excluded}）"


def ai_day_lines(d: AiDay, with_backlog: bool) -> list[Line]:
    lines: list[Line] = [f"{x.theme}：{x.text}" for x in d.done]
    lines += [f"返事待ち ［{x.theme}］{x.text}" for x in d.pending]
    lines += [f"確認したい決定 ［{x.theme}］{x.text}{CONFLICT_NOTE if x.conflict else ''}" for x in d.decisions]
    if with_backlog and d.backlog_open:
        lines.append(f"溜まっている未解決 {d.backlog_open} 件（直近 {d.backlog_days} 日）")
    return lines


def ai_sections(b: Briefing) -> list[tuple[str, list[Line]]]:
    """kioku の日ごとのまとめの節（ブリーフィングは前日の分だけを渡す）。届かなかったときは一言だけ。"""
    if b.ai_note:
        return [("AI との作業", [b.ai_note])]
    return [(ai_day_title(d), ai_day_lines(d, i == 0)) for i, d in enumerate(b.ai_days)]


def render_text(b: Briefing) -> str:
    out = [b.subject, ""]
    for title, lines in _sections(b):
        out.append(f"■ {title}")
        out.extend(f"  {line if isinstance(line, str) else line[0]}" for line in lines)
        out.append("")
    out.append(f"— {FOOTER}")
    return "\n".join(out) + "\n"


def render_html(b: Briefing) -> str:
    parts = [
        "<html><body style=\"font-family: -apple-system, 'Hiragino Sans', sans-serif; font-size: 14px; line-height: 1.6;\">",
        f"<h2 style=\"font-size: 16px;\">{html.escape(b.subject)}</h2>",
    ]
    for title, lines in _sections(b):
        color = "#b00020" if title == "警告" else "#222"
        parts.append(f"<h3 style=\"font-size: 15px; color: {color}; margin-bottom: 4px;\">{html.escape(title)}</h3><ul style=\"margin-top: 0;\">")
        for line in lines:
            if isinstance(line, str):
                parts.append(f"<li>{html.escape(line)}</li>")
            else:
                color = URGENCY_COLORS.get(line[1], "#222")
                parts.append(f"<li style=\"border-left: 4px solid {color}; padding-left: 6px; list-style: none; margin-left: -20px;\">{html.escape(line[0])}</li>")
        parts.append("</ul>")
    parts.append(f"<p style=\"color: #888; font-size: 12px;\">{html.escape(FOOTER)}</p></body></html>")
    return "".join(parts)
