"""作業の枠の自動提案の試験（合成データのみ）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from hibi.calendar.gcal import GoogleCalendar, WriteNotAllowed
from hibi.config import ConfigError, PlannerConfig, parse_config
from hibi.planner import Block, apply_plan, detect_declined, eligible, plan, read_declined, run
from hibi.store import Store
from hibi.tasks.model import Task

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 23, 9, 0, tzinfo=JST)  # 月曜
CFG = PlannerConfig()


def _t(tid: str = "a", due: str = "2026-11-27", est: int = 120, importance: str = "medium", **kw: Any) -> Task:
    return Task(id=tid, title=f"タスク {tid}", due=due, estimate_minutes=est, importance=importance, **kw)


def _dt(day: int, hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 11, day, hh, mm, tzinfo=JST)


def test_eligibility() -> None:
    assert eligible(_t(), NOW, set())
    assert not eligible(_t(est=15), NOW, set())  # 見積もりが短い
    assert not eligible(_t(importance="low"), NOW, set())
    assert not eligible(_t(due="2026-12-20"), NOW, set())  # 先すぎる
    assert not eligible(_t(due="2026-11-23"), NOW, set())  # 今日が期限（今すぐ）
    assert not eligible(_t(status="waiting"), NOW, set())
    assert not eligible(Task(id="x", title="x", due="2026-11-27"), NOW, set())  # 見積もりなし
    assert not eligible(_t(), NOW, {("a", "2026-11-27")})  # 本人が消した
    assert eligible(_t(), NOW, {("a", "2026-11-26")})  # 期限が変われば、また置く


def test_places_earliest_slot_before_due_and_splits_long_tasks() -> None:
    result = plan({"a": _t(est=300)}, [], [], set(), NOW, CFG)
    assert [(b.start.day, b.start.hour, b.minutes) for b in result.add] == [(24, 9, 120), (24, 11, 120), (25, 9, 60)]
    assert all(b.start.date() < _dt(27, 0).date() for b in result.add)  # 期限の前日まで
    # 1 日 2 枠まで：3 枠目は翌日
    assert [b.start.day for b in result.add] == [24, 24, 25]
    assert sum(b.minutes for b in result.add) == 300
    assert [b.hibi_id for b in result.add] == ["work-a-1", "work-a-2", "work-a-3"]


def test_avoids_busy_weekends_and_respects_caps() -> None:
    busy = [(_dt(24, 9), _dt(24, 12)), (_dt(24, 13), _dt(24, 18))]  # 11/24 は 12 時台だけ空き
    result = plan({"a": _t(est=60)}, busy, [], set(), NOW, CFG)
    assert (result.add[0].start.day, result.add[0].start.hour) == (24, 12)
    fri = plan({"a": _t(due="2026-11-30", est=120)}, [(_dt(d, 9), _dt(d, 18)) for d in (24, 25, 26, 27)], [], set(), NOW, CFG)
    assert fri.add == []  # 土日には置かない
    many = {f"t{i}": _t(f"t{i}", est=60) for i in range(10)}
    capped = plan(many, [], [], set(), NOW, PlannerConfig(max_total=4))
    assert len(capped.add) == 4
    per_day = plan(many, [], [], set(), NOW, CFG)
    assert max(sum(1 for b in per_day.add if b.start.day == d) for d in {24, 25, 26}) <= 2


def test_keeps_valid_blocks_and_removes_stale_ones() -> None:
    keep = Block("a", _dt(24, 9), _dt(24, 11), "work-a-1", "e1")
    changed_due = Block("b", _dt(26, 9), _dt(26, 11), "work-b-1", "e2")  # 期限 11/26 に変わった（その日は置かない）
    gone = Block("zz", _dt(25, 9), _dt(25, 10), "work-zz-1", "e3")  # タスクが無い
    clash = Block("a", _dt(25, 9), _dt(25, 10), "work-a-2", "e4")  # 本カレンダーに予定が入った
    tasks = {"a": _t("a", est=180), "b": _t("b", due="2026-11-26", est=60)}
    result = plan(tasks, [(_dt(25, 9, 30), _dt(25, 10, 30))], [keep, changed_due, gone, clash], set(), NOW, CFG)
    assert [b.hibi_id for b in result.keep] == ["work-a-1"]
    assert {b.hibi_id for b in result.remove} == {"work-b-1", "work-zz-1", "work-a-2"}
    # 足りない分（a は 60 分、b は 60 分）を新しく置く。番号は空いているものから
    assert sum(b.minutes for b in result.add if b.task_id == "a") == 60
    assert {b.hibi_id for b in result.add if b.task_id == "a"} <= {"work-a-2", "work-a-3"}


def test_reduced_estimate_drops_trailing_blocks() -> None:
    blocks = [Block("a", _dt(24, 9), _dt(24, 11), "work-a-1", "e1"), Block("a", _dt(24, 11), _dt(24, 13), "work-a-2", "e2")]
    result = plan({"a": _t(est=120)}, [], blocks, set(), NOW, CFG)
    assert [b.hibi_id for b in result.keep] == ["work-a-1"] and [b.hibi_id for b in result.remove] == ["work-a-2"]
    assert result.add == []


class FakeCal:
    def __init__(self) -> None:
        self.events: dict[str, dict[str, Any]] = {}
        self.writable: set[str] = set()

    def allow_write(self, cid: str) -> None:
        self.writable.add(cid)

    def insert_event(self, cid: str, event: dict[str, Any], hibi_id: str) -> tuple[dict[str, Any], bool]:
        assert cid in self.writable and "attendees" not in event
        if hibi_id in self.events:
            return {"id": self.events[hibi_id]["id"]}, False
        self.events[hibi_id] = {"id": f"ev{len(self.events) + 1}", **event}
        return {"id": self.events[hibi_id]["id"]}, True

    def delete_event(self, cid: str, event_id: str) -> None:
        assert cid in self.writable
        for key, ev in list(self.events.items()):
            if ev["id"] == event_id:
                del self.events[key]


def _cache(store: Store, calendar_id: str, event_id: str, hibi_id: str, start: datetime, end: datetime) -> None:
    store.conn.execute(
        "INSERT INTO calendar_events (calendar_id, event_id, summary, start, end, all_day, transparency, hibi_id, fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (calendar_id, event_id, "x", start.isoformat(), end.isoformat(), 0, "transparent", hibi_id, "x"),
    )
    store.conn.commit()


def test_apply_is_logged_and_idempotent(tmp_path: Path) -> None:
    store = Store.open(tmp_path)
    store.set_meta("proposal_calendar_id", "prop")
    tasks = {"a": _t(est=120)}
    cal = FakeCal()
    p1, r1, _ = run(tmp_path, store, cal, tasks, CFG, NOW)  # type: ignore[arg-type]
    assert r1 is not None and r1.added == 1 and len(cal.events) == 1
    p1b, r1b, _ = run(tmp_path, store, cal, tasks, CFG, NOW)  # 写しにまだ載っていなくても、二重には作らない
    assert r1b is not None and r1b.added == 0 and len(cal.events) == 1
    log = [json.loads(line) for line in (tmp_path / "calendar-writes.jsonl").read_text().splitlines()]
    assert len(log) == 1 and log[0]["via"] == "planner" and log[0]["task_id"] == "a" and log[0]["due"] == "2026-11-27"
    # dry-run は何も書かない
    cal2 = FakeCal()
    _, applied, _ = run(tmp_path, store, cal2, {"b": _t("b")}, CFG, NOW, dry_run=True)  # type: ignore[arg-type]
    assert applied is None and cal2.events == {}


def test_user_deletion_is_declined_until_due_changes(tmp_path: Path) -> None:
    store = Store.open(tmp_path)
    store.set_meta("proposal_calendar_id", "prop")
    tasks = {"a": _t(est=120)}
    cal = FakeCal()
    run(tmp_path, store, cal, tasks, CFG, NOW)  # type: ignore[arg-type]
    # 書き込みの記録の時刻は実時刻なので、猶予の判定のために記録を古くする
    path = tmp_path / "calendar-writes.jsonl"
    rec = json.loads(path.read_text().splitlines()[0])
    rec["ts"] = (NOW - timedelta(hours=2)).isoformat()
    path.write_text(json.dumps(rec) + "\n")
    assert detect_declined(tmp_path, store, "prop", NOW) == 1
    assert read_declined(tmp_path) == {("a", "2026-11-27")}
    assert detect_declined(tmp_path, store, "prop", NOW) == 0  # 二度は数えない
    assert plan(tasks, [], [], read_declined(tmp_path), NOW, CFG).add == []
    moved = {"a": _t(due="2026-11-28", est=120)}
    assert plan(moved, [], [], read_declined(tmp_path), NOW, CFG).add != []  # 期限が変われば、また置く


def test_present_in_cache_is_not_declined(tmp_path: Path) -> None:
    store = Store.open(tmp_path)
    store.set_meta("proposal_calendar_id", "prop")
    cal = FakeCal()
    run(tmp_path, store, cal, {"a": _t()}, CFG, NOW)  # type: ignore[arg-type]
    path = tmp_path / "calendar-writes.jsonl"
    rec = json.loads(path.read_text().splitlines()[0])
    rec["ts"] = (NOW - timedelta(hours=2)).isoformat()
    path.write_text(json.dumps(rec) + "\n")
    _cache(store, "prop", rec["event_id"], rec["hibi_id"], datetime.fromisoformat(rec["start"]), datetime.fromisoformat(rec["start"]) + timedelta(hours=2))
    assert detect_declined(tmp_path, store, "prop", NOW) == 0


def test_planner_config() -> None:
    assert not parse_config({}).planner.enabled
    cfg = parse_config({"planner": {"enabled": True, "max_total": 5}}).planner
    assert cfg.enabled and cfg.max_total == 5 and cfg.work_start == 9
    for bad in ({"enabled": "yes"}, {"work_start": 18, "work_end": 9}, {"max_per_day": 0}, {"max_block_minutes": 15}):
        with pytest.raises(ConfigError):
            parse_config({"planner": bad})
