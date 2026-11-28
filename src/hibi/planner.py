"""作業の枠の自動提案（design.md §8.1）。提案用のカレンダー「hibi 提案」にだけ書く。

期限と見積もりのあるタスクについて、期限の前の空きに作業の枠を置く。置き方の規則は設計書のとおり。
計画（plan）は純粋な関数で、何を残し・足し・消すかだけを決める。書き込み（apply）は別の関数で、記録を残す。

- 枠の `hibi_id` は `work-<タスク id>-<番号>`。同じ枠は二度作らない
- 本人が提案をカレンダーで消したら「採らない」の印（plan-declined.jsonl）にして、期限が変わるまで同じタスクには置かない
- 設定 `[planner] enabled = true` のときだけ、取り込みのあとに自動で動く
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from hibi.brief import _parse_when
from hibi.calendar.collect import PROPOSAL_META_KEY
from hibi.calendar.gcal import CalendarError, GoogleCalendar, WriteNotAllowed, append_write_log
from hibi.config import PlannerConfig
from hibi.store import Store
from hibi.tasks.model import Task, sort_key, urgency

WORK_PREFIX = "work-"
DECLINED_FILE = "plan-declined.jsonl"
SLOT_GRID_MINUTES = 30
MIN_ESTIMATE_MINUTES = 30
ELIGIBLE_URGENCY = ("near", "week")
ELIGIBLE_IMPORTANCE = ("high", "medium")
ELIGIBLE_STATUS = ("todo", "doing")
# 挿入の直後は写し（15 分ごとの取り込み）に載らないので、この時間は「消された」とみなさない
DECLINE_GRACE = timedelta(minutes=30)
MAX_WRITES_PER_RUN = 20
SUMMARY_PREFIX = "［作業］"
_WORK_ID_RE = re.compile(r"^work-(?P<task>.+)-(?P<n>\d+)$")


@dataclass(frozen=True)
class Block:
    task_id: str
    start: datetime
    end: datetime
    hibi_id: str = ""
    event_id: str = ""

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)


@dataclass
class Plan:
    keep: list[Block] = field(default_factory=list)
    add: list[Block] = field(default_factory=list)
    remove: list[Block] = field(default_factory=list)
    eligible: int = 0


def eligible(task: Task, now: datetime, declined: set[tuple[str, str]]) -> bool:
    return (
        task.is_open and not task.snoozed(now) and task.status in ELIGIBLE_STATUS
        and bool(task.due) and (task.estimate_minutes or 0) >= MIN_ESTIMATE_MINUTES
        and task.importance in ELIGIBLE_IMPORTANCE and urgency(task, now) in ELIGIBLE_URGENCY
        and (task.id, task.due or "") not in declined
    )


def window(task: Task, now: datetime) -> tuple[date, date]:
    """置いてよい日（含む）：明日から期限の前日まで。"""
    due = task.due_at(now.tzinfo)
    assert due is not None
    return now.date() + timedelta(days=1), due.date() - timedelta(days=1)


def _align(moment: datetime) -> datetime:
    extra = (-(moment.minute % SLOT_GRID_MINUTES)) % SLOT_GRID_MINUTES
    return (moment + timedelta(minutes=extra)).replace(second=0, microsecond=0)


def _free_gaps(day: date, busy: list[tuple[datetime, datetime]], cfg: PlannerConfig, tz: Any) -> list[tuple[datetime, datetime]]:
    start, end = datetime.combine(day, time(cfg.work_start), tzinfo=tz), datetime.combine(day, time(cfg.work_end), tzinfo=tz)
    gaps, cursor = [], start
    for b_start, b_end in sorted(busy):
        if b_end <= cursor or b_start >= end:
            continue
        if b_start > cursor:
            gaps.append((cursor, b_start))
        cursor = max(cursor, b_end)
    if cursor < end:
        gaps.append((cursor, end))
    return gaps


def _overlaps(a: tuple[datetime, datetime], busy: list[tuple[datetime, datetime]]) -> bool:
    return any(b_start < a[1] and a[0] < b_end for b_start, b_end in busy)


def _chunk(remaining: int, cfg: PlannerConfig) -> int:
    rounded = -(-remaining // SLOT_GRID_MINUTES) * SLOT_GRID_MINUTES
    return min(cfg.max_block_minutes, rounded)


def plan(tasks: dict[str, Task], busy: list[tuple[datetime, datetime]], existing: list[Block], declined: set[tuple[str, str]],
         now: datetime, cfg: PlannerConfig) -> Plan:
    """残す・足す・消す枠を決める。`busy` は本カレンダー側の予定（提案は含めない）。"""
    result = Plan()
    candidates = {t.id: t for t in tasks.values() if eligible(t, now, declined)}
    result.eligible = len(candidates)
    tz = now.tzinfo

    # 既存の枠のうち、いまも成り立つものだけ残す
    kept_by_task: dict[str, list[Block]] = {}
    for block in sorted(existing, key=lambda b: b.start):
        task = candidates.get(block.task_id)
        ok = False
        if task is not None and block.start > now:
            first, last = window(task, now)
            ok = first <= block.start.date() <= last and not _overlaps((block.start, block.end), busy)
        if ok:
            kept_by_task.setdefault(block.task_id, []).append(block)
        else:
            result.remove.append(block)
    for task_id, blocks in kept_by_task.items():
        need = candidates[task_id].estimate_minutes or 0
        # 見積もりが減ったとき、後ろの枠から外す
        while len(blocks) > 1 and sum(b.minutes for b in blocks) - blocks[-1].minutes >= need:
            result.remove.append(blocks.pop())
        result.keep.extend(blocks)
    # 全体の上限を超える分は、後ろの枠から外す
    result.keep.sort(key=lambda b: b.start)
    while len(result.keep) > cfg.max_total:
        result.remove.append(result.keep.pop())

    # 足りない分を空きに置く
    placed = list(result.keep)
    per_day: dict[date, int] = {}
    for b in placed:
        per_day[b.start.date()] = per_day.get(b.start.date(), 0) + 1
    used_ids = {b.hibi_id for b in placed}
    for task in sorted(candidates.values(), key=lambda t: sort_key(t, now)):
        blocks_here = [b for b in placed if b.task_id == task.id]
        remaining = (task.estimate_minutes or 0) - sum(b.minutes for b in blocks_here)
        first, last = window(task, now)
        day = first
        while remaining > 0 and len(blocks_here) < cfg.max_blocks_per_task and len(placed) < cfg.max_total and day <= last:
            if (cfg.skip_weekends and day.weekday() >= 5) or per_day.get(day, 0) >= cfg.max_per_day:
                day += timedelta(days=1)
                continue
            taken = busy + [(b.start, b.end) for b in placed if b.start.date() == day]
            size = timedelta(minutes=_chunk(remaining, cfg))
            slot = next(((s, s + size) for g0, g1 in _free_gaps(day, taken, cfg, tz) for s in [_align(g0)] if s + size <= g1), None)
            if slot is None:
                day += timedelta(days=1)
                continue
            n = 1
            while f"{WORK_PREFIX}{task.id}-{n}" in used_ids:
                n += 1
            hibi_id = f"{WORK_PREFIX}{task.id}-{n}"
            used_ids.add(hibi_id)
            block = Block(task.id, slot[0], slot[1], hibi_id)
            placed.append(block)
            blocks_here.append(block)
            result.add.append(block)
            per_day[day] = per_day.get(day, 0) + 1
            remaining -= block.minutes
    return result


# --- 写しと記録の読み書き
def read_existing(store: Store, proposal_id: str, tz: Any) -> list[Block]:
    """提案用のカレンダーの写しにある、作業の枠。"""
    out = []
    for row in store.conn.execute("SELECT * FROM calendar_events WHERE calendar_id = ? AND hibi_id LIKE ?", (proposal_id, f"{WORK_PREFIX}%")):
        m = _WORK_ID_RE.match(row["hibi_id"] or "")
        if not m:
            continue
        s, _ = _parse_when(row["start"], tz)
        e, _ = _parse_when(row["end"], tz)
        out.append(Block(m.group("task"), s, e, row["hibi_id"], row["event_id"]))
    return out


def read_busy(store: Store, proposal_id: str | None, now: datetime) -> list[tuple[datetime, datetime]]:
    """本カレンダー側の、時刻のある予定（「空き」の予定と提案は除く）。"""
    tz = now.tzinfo
    out = []
    for row in store.conn.execute("SELECT * FROM calendar_events WHERE all_day = 0 AND COALESCE(transparency, '') != 'transparent'"):
        if row["calendar_id"] == proposal_id:
            continue
        s, _ = _parse_when(row["start"], tz)
        e, _ = _parse_when(row["end"], tz)
        out.append((s, e))
    return out


def read_declined(home: Path) -> set[tuple[str, str]]:
    path = home / DECLINED_FILE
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


def _append_declined(home: Path, record: dict[str, Any]) -> None:
    fd = os.open(home / DECLINED_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with open(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": datetime.now().astimezone().isoformat(timespec="seconds"), **record}, ensure_ascii=False) + "\n")


def detect_declined(home: Path, store: Store, proposal_id: str, now: datetime) -> int:
    """hibi が置いた枠が、猶予のあとにカレンダーから消えていれば、本人が消したとみなして印を付ける。"""
    path = home / "calendar-writes.jsonl"
    if not path.exists():
        return 0
    inserted: dict[str, dict[str, Any]] = {}
    deleted: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("action") == "insert_event" and str(rec.get("hibi_id", "")).startswith(WORK_PREFIX) and rec.get("event_id"):
            inserted[rec["event_id"]] = rec
        elif rec.get("action") == "delete_event" and rec.get("event_id"):
            deleted.add(rec["event_id"])
    present = {r["event_id"] for r in store.conn.execute("SELECT event_id FROM calendar_events WHERE calendar_id = ?", (proposal_id,))}
    declined = read_declined(home)
    count = 0
    for event_id, rec in inserted.items():
        key = (rec.get("task_id", ""), rec.get("due", ""))
        if event_id in deleted or event_id in present or not key[0] or key in declined:
            continue
        start = datetime.fromisoformat(rec["start"]) if rec.get("start") else None
        if start is None or start <= now or now - datetime.fromisoformat(rec["ts"]) < DECLINE_GRACE:
            continue
        _append_declined(home, {"task_id": key[0], "due": key[1], "hibi_id": rec["hibi_id"], "reason": "本人がカレンダーから消した"})
        declined.add(key)
        count += 1
    return count


@dataclass
class ApplyResult:
    added: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)


def apply_plan(plan_: Plan, cal: GoogleCalendar, proposal_id: str, tasks: dict[str, Task], home: Path,
               max_writes: int = MAX_WRITES_PER_RUN) -> ApplyResult:
    """計画を提案用のカレンダーに反映する。書き込みはすべて calendar-writes.jsonl に残す。"""
    result = ApplyResult()
    cal.allow_write(proposal_id)
    writes = 0
    for block in plan_.remove:
        if writes >= max_writes or not block.event_id:
            continue
        try:
            cal.delete_event(proposal_id, block.event_id)
        except (CalendarError, WriteNotAllowed) as exc:
            result.errors.append(f"消せません {block.hibi_id}: {exc}")
            continue
        append_write_log(home, {"action": "delete_event", "calendar_id": proposal_id, "event_id": block.event_id,
                                "hibi_id": block.hibi_id, "via": "planner"})
        result.removed += 1
        writes += 1
    for block in plan_.add:
        if writes >= max_writes:
            break
        task = tasks[block.task_id]
        event = {
            "summary": f"{SUMMARY_PREFIX}{task.title}"[:200],
            "description": f"hibi が置いた作業の枠。タスク {task.id[-8:]}（期限 {task.due}）。要らなければ、このまま消してください。",
            "start": {"dateTime": block.start.isoformat()}, "end": {"dateTime": block.end.isoformat()},
            "transparency": "transparent",
        }
        try:
            created, made = cal.insert_event(proposal_id, event, block.hibi_id)
        except (CalendarError, WriteNotAllowed) as exc:
            result.errors.append(f"置けません {block.hibi_id}: {exc}")
            continue
        if made:
            append_write_log(home, {"action": "insert_event", "calendar_id": proposal_id, "event_id": created["id"], "hibi_id": block.hibi_id,
                                    "via": "planner", "task_id": block.task_id, "due": task.due, "start": block.start.isoformat()})
            result.added += 1
            writes += 1
    return result


def run(home: Path, store: Store, cal: GoogleCalendar, tasks: dict[str, Task], cfg: PlannerConfig, now: datetime,
        dry_run: bool = False) -> tuple[Plan, ApplyResult | None, int]:
    """取り込みのあとの 1 回分。戻り値は（計画, 反映の結果, 新しく「採らない」にした数）。"""
    proposal_id = store.get_meta(PROPOSAL_META_KEY)
    if not proposal_id:
        raise ValueError("提案用のカレンダーがありません（hibi calendar setup-proposal）")
    newly_declined = 0 if dry_run else detect_declined(home, store, proposal_id, now)
    plan_ = plan(tasks, read_busy(store, proposal_id, now), read_existing(store, proposal_id, now.tzinfo), read_declined(home), now, cfg)
    if dry_run:
        return plan_, None, 0
    return plan_, apply_plan(plan_, cal, proposal_id, tasks, home), newly_declined
