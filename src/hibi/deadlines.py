"""メールから抽出した締切・会議を、提案用のカレンダーに自動で置く（本カレンダーには書かない）。

- 対象：メール由来で開いている、期限のあるタスク（source.kind が設定の kinds、既定は deadline と meeting）
- 締切：期限の時刻で終わる 1 時間（日付だけなら DEFAULT_END_HOUR 時で終わる）
- 会議：期限の時刻から始まる 1 時間（日付だけなら DEFAULT_START_HOUR 時から）
- 1 つの（タスク, 期限）につき 1 回だけ置く。本人が提案を消しても、置き直さない（記録は deadline-proposed.jsonl）
- 本カレンダーへ移すのは本人の指示のあとだけ（hibi_calendar_create の promote）
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from hibi.calendar.gcal import GoogleCalendar
from hibi.config import DeadlineConfig
from hibi.tasks.model import Task
from hibi.tools import propose_event

LEDGER_FILE = "deadline-proposed.jsonl"
DEFAULT_END_HOUR = 17
DEFAULT_START_HOUR = 9
SLOT = timedelta(hours=1)
MAX_PER_RUN = 10


@dataclass
class DeadlineResult:
    proposed: int = 0
    errors: list[str] = field(default_factory=list)


def read_ledger(home: Path) -> set[tuple[str, str]]:
    path = home / LEDGER_FILE
    if not path.exists():
        return set()
    out = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
            out.add((rec["task_id"], rec["due"]))
        except (ValueError, KeyError):
            continue
    return out


def _append_ledger(home: Path, record: dict[str, Any]) -> None:
    fd = os.open(home / LEDGER_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with open(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": datetime.now().astimezone().isoformat(timespec="seconds"), **record}, ensure_ascii=False) + "\n")


def eligible(task: Task, kinds: tuple[str, ...], now: datetime, done: set[tuple[str, str]]) -> bool:
    return (
        task.is_open and bool(task.due) and task.source.get("type") == "mail" and task.source.get("kind") in kinds
        and (task.id, task.due or "") not in done and (task.due_at(now.tzinfo) or now) >= now
    )


def slot(task: Task, now: datetime) -> tuple[datetime, datetime]:
    """締切は期限で終わる 1 時間、会議は期限から始まる 1 時間。日付だけの期限は既定の時刻にする。"""
    due = task.due_at(now.tzinfo)
    assert due is not None
    timed = bool(task.due and "T" in task.due)
    if task.source.get("kind") == "meeting":
        start = due if timed else datetime.combine(due.date(), time(DEFAULT_START_HOUR), tzinfo=now.tzinfo)
        return start, start + SLOT
    end = due if timed else datetime.combine(due.date(), time(DEFAULT_END_HOUR), tzinfo=now.tzinfo)
    return end - SLOT, end


def run(home: Path, tasks: dict[str, Task], cfg: DeadlineConfig, now: datetime, cal: GoogleCalendar | None = None,
        max_writes: int = MAX_PER_RUN) -> DeadlineResult:
    result = DeadlineResult()
    done = read_ledger(home)
    factory = (lambda _home: cal) if cal else None
    for task in sorted(tasks.values(), key=lambda t: t.due or ""):
        if result.proposed >= max_writes:
            break
        if not eligible(task, cfg.kinds, now, done):
            continue
        start, end = slot(task, now)
        if start < now - timedelta(days=1):
            continue
        description = f"メール「{task.source.get('subject', '')}」（{task.source.get('from', '')}）から。タスク {task.id}。"
        try:
            made = propose_event(home, now, task.title, start.isoformat(), end.isoformat(), description, calendar_factory=factory)
        except Exception as exc:  # noqa: BLE001 次の回に回す（記録しない）
            result.errors.append(f"{task.id}: {type(exc).__name__}: {exc}")
            continue
        _append_ledger(home, {"task_id": task.id, "due": task.due, "hibi_id": made["hibi_id"], "event_id": made["event_id"]})
        done.add((task.id, task.due or ""))
        result.proposed += 1 if made["created"] else 0
    return result
