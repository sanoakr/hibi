"""タスクの表と緊急度（design.md §6.1〜§6.3）。

操作の記録（イベント）を古い順に再生してタスクの表を作る。緊急度は保存せず、毎回計算する。
重要度は強さの順（人 > 規則 > LLM）で、弱い書き手は強い書き手の値を上書きしない。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any

KINDS = ("short", "long", "recurring")
STATUSES = ("todo", "doing", "waiting", "done", "cancelled", "dismissed")
OPEN_STATUSES = frozenset({"todo", "doing", "waiting"})
IMPORTANCE = ("high", "medium", "low")
OPS = ("create", "update", "complete", "cancel", "dismiss", "reopen", "snooze", "touch")
# 書き手の強さ（大きいほど強い）。重要度・期限などの値は、弱い書き手が強い書き手の値を上書きしない
ACTOR_RANK = {"llm": 1, "rule": 2, "user": 3}
PROTECTED_FIELDS = ("importance", "due", "title", "estimate_minutes", "kind")
STALE_DAYS = 14
NEAR_DAYS = 2
WEEK_DAYS = 7
DEFAULT_DUE_TIME = time(23, 59)

URGENCY_LEVELS = ("overdue", "now", "near", "week", "later", "none")
URGENCY_LABELS = {"overdue": "期限切れ", "now": "今すぐ", "near": "近い", "week": "今週", "later": "先", "none": "期限なし"}
IMPORTANCE_LABELS = {"high": "高", "medium": "中", "low": "低"}
KIND_MARKS = {"short": "●", "long": "◆", "recurring": "↻"}


def actor_rank(actor: str) -> int:
    return ACTOR_RANK.get(actor.split(":", 1)[0], 0)


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    kind: str = "short"
    status: str = "todo"
    due: str | None = None  # YYYY-MM-DD か YYYY-MM-DDTHH:MM（ローカル時刻）
    estimate_minutes: int | None = None
    importance: str = "medium"
    parent_id: str | None = None
    template_id: str | None = None
    source: dict[str, Any] = field(default_factory=dict)
    snooze_until: str | None = None
    created_at: str = ""
    created_by: str = ""
    updated_at: str = ""
    last_activity: str = ""
    field_actors: dict[str, str] = field(default_factory=dict)  # 値ごとの最後の書き手（上書きの強さの判定に使う）
    note: str = ""

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    def due_at(self, tz: Any) -> datetime | None:
        """期限の日時。日付だけなら、その日の終わり。"""
        if not self.due:
            return None
        if "T" in self.due:
            parsed = datetime.fromisoformat(self.due)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)
        return datetime.combine(date.fromisoformat(self.due), DEFAULT_DUE_TIME, tzinfo=tz)

    def snoozed(self, now: datetime) -> bool:
        if not self.snooze_until:
            return False
        return date.fromisoformat(self.snooze_until[:10]) > now.date()

    def stale(self, now: datetime) -> bool:
        """長期タスクで、14 日動きが無い。"""
        if self.kind != "long" or not self.is_open or not self.last_activity:
            return False
        return now - datetime.fromisoformat(self.last_activity) > timedelta(days=STALE_DAYS)


def slack_days(task: Task, now: datetime) -> int | None:
    """遅くとも開始する日まで、あと何日あるか（日付の差。期限が日付だけのとき、23:59 との時間差で 1 日ずれないように）。
    期限が無い・過ぎた・今すぐのときは None。"""
    due = task.due_at(now.tzinfo)
    if due is None or due < now:
        return None
    start_by = due - timedelta(minutes=task.estimate_minutes or 0)  # 遅くともこの時に始める
    if due.date() == now.date() or start_by <= now:
        return None
    return (start_by.date() - now.date()).days


def urgency(task: Task, now: datetime) -> str:
    """余裕 = 期限 − いま − 見積もり で緊急度を決める（design.md §6.2）。"""
    due = task.due_at(now.tzinfo)
    if due is None:
        return "none"
    if due < now:
        return "overdue"
    slack = slack_days(task, now)
    if slack is None:
        return "now"
    if slack <= NEAR_DAYS:
        return "near"
    if slack <= WEEK_DAYS:
        return "week"
    return "later"


def _apply_fields(task: Task, fields: dict[str, Any], actor: str, ts: str) -> Task:
    """値を当てる。守る値は、いまの書き手より弱い書き手からは上書きしない。"""
    changes: dict[str, Any] = {}
    actors = dict(task.field_actors)
    for key, value in fields.items():
        if not hasattr(task, key) or key in ("id", "field_actors"):
            continue
        if key in PROTECTED_FIELDS and key in actors and actor_rank(actors[key]) > actor_rank(actor):
            continue
        changes[key] = value
        actors[key] = actor
    return replace(task, **changes, field_actors=actors, updated_at=ts)


def apply_event(tasks: dict[str, Task], event: dict[str, Any]) -> None:
    """イベント 1 件を表に当てる。壊れたイベントや、無いタスクへの操作は無視する（記録は残る）。"""
    op, task_id, actor, ts = event.get("op"), event.get("task_id"), event.get("actor", ""), event.get("ts", "")
    fields = event.get("fields") or {}
    if not task_id or op not in OPS:
        return
    if op == "create":
        if task_id in tasks:
            return
        base = Task(id=task_id, title=str(fields.get("title") or "（無題）"), created_at=ts, created_by=actor, last_activity=ts)
        tasks[task_id] = _apply_fields(base, {k: v for k, v in fields.items() if k != "title"} | {"title": base.title}, actor, ts)
        return
    task = tasks.get(task_id)
    if task is None:
        return
    status_by_op = {"complete": "done", "cancel": "cancelled", "dismiss": "dismissed", "reopen": "todo"}
    if op in status_by_op:
        task = replace(task, status=status_by_op[op], updated_at=ts, last_activity=ts, snooze_until=None if op == "reopen" else task.snooze_until)
    elif op == "snooze":
        task = replace(task, snooze_until=fields.get("until"), updated_at=ts)
    elif op == "touch":
        task = replace(task, last_activity=ts, updated_at=ts)
    elif op == "update":
        task = _apply_fields(task, fields, actor, ts)
        if "status" in fields or "note" in fields:
            task = replace(task, last_activity=ts)
    tasks[task_id] = task


def replay(events: list[dict[str, Any]]) -> dict[str, Task]:
    tasks: dict[str, Task] = {}
    for event in events:
        apply_event(tasks, event)
    return tasks


def sort_key(task: Task, now: datetime) -> tuple[int, int, str]:
    """緊急度 → 重要度 → 期限の順。"""
    due = task.due_at(now.tzinfo)
    return (URGENCY_LEVELS.index(urgency(task, now)), IMPORTANCE.index(task.importance), due.isoformat() if due else "~")
