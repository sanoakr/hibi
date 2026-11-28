"""タスクの土台の試験（合成データのみ）。"""
from __future__ import annotations

import stat
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from hibi.brief import build_briefing, render_html, render_text
from hibi.config import ConfigError
from hibi.store import Store
from hibi.tasks.commands import parse_due
from hibi.tasks.log import TaskLog
from hibi.tasks.model import Task, replay, slack_days, sort_key, urgency
from hibi.tasks.recurring import generate, instance_id, load_templates

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 23, 9, 0, tzinfo=JST)  # 月曜


def _ev(op: str, tid: str, actor: str = "user", ts: str = "2026-11-20T10:00:00+09:00", **fields: object) -> dict[str, object]:
    return {"ts": ts, "op": op, "task_id": tid, "actor": actor, "fields": fields}


def test_urgency_levels() -> None:
    def u(due: str | None, est: int | None = None) -> str:
        return urgency(Task(id="x", title="t", due=due, estimate_minutes=est), NOW)

    assert u(None) == "none"
    assert u("2026-11-22") == "overdue"
    assert u("2026-11-23") == "now"  # 今日が期限
    assert u("2026-11-24T10:00", est=25 * 60) == "now"  # 余裕が 0 以下
    assert u("2026-11-25") == "near"
    assert u("2026-11-29") == "week"
    assert u("2026-12-10") == "later"


def test_slack_days() -> None:
    def k(due: str | None, est: int | None = None) -> int | None:
        return slack_days(Task(id="x", title="t", due=due, estimate_minutes=est), NOW)

    assert k(None) is None and k("2026-11-22") is None  # 期限なし・期限切れ
    assert k("2026-11-23") is None and k("2026-11-24T10:00", est=25 * 60) is None  # 今すぐ
    assert k("2026-11-25") == 2 and k("2026-12-03") == 10
    assert k("2026-12-03", est=24 * 60) == 9  # 見積もりの分だけ開始が早まる


def test_replay_status_and_protection() -> None:
    events = [
        _ev("create", "a", "llm:extract-v1", title="返信する", importance="low", due="2026-11-25"),
        _ev("update", "a", "user", importance="high"),
        _ev("update", "a", "llm:extract-v1", importance="low", due="2026-11-30"),  # 人の値は LLM で上書きしない
        _ev("update", "a", "rule", title="返信する（規則）"),
        _ev("complete", "a", "rule"),
        _ev("create", "a", "user", title="二重の作成は無視"),
        _ev("update", "missing", "user", title="無いタスク"),
        {"op": "bogus", "task_id": "a"},
    ]
    t = replay(events)["a"]
    assert t.importance == "high"  # 人が変えた値が残る
    assert t.due == "2026-11-30"  # 期限は人が変えていないので LLM の新しい値
    assert t.title == "返信する（規則）" and t.status == "done" and t.created_by == "llm:extract-v1"
    assert "missing" not in replay(events)


def test_reopen_snooze_and_stale() -> None:
    events = [
        _ev("create", "l", title="論文", kind="long", ts="2026-11-01T10:00:00+09:00"),
        _ev("snooze", "l", until="2026-11-25"),
    ]
    t = replay(events)["l"]
    assert t.snoozed(NOW) and not t.snoozed(NOW + timedelta(days=3))
    assert t.stale(NOW)  # 11/1 から動きが無い
    t2 = replay(events + [_ev("touch", "l", ts="2026-11-22T10:00:00+09:00")])["l"]
    assert not t2.stale(NOW)


def test_sort_key_orders_by_urgency_then_importance() -> None:
    tasks = [
        Task(id="1", title="a", due="2026-12-20", importance="high"),
        Task(id="2", title="b", due="2026-11-22", importance="low"),
        Task(id="3", title="c", due="2026-11-22", importance="high"),
        Task(id="4", title="d"),
    ]
    assert [t.id for t in sorted(tasks, key=lambda t: sort_key(t, NOW))] == ["3", "2", "1", "4"]


def test_log_append_find_and_permissions(tmp_path: Path) -> None:
    log = TaskLog(tmp_path)
    log.append("create", "t-20261123-abcd1234", "user", {"title": "x"})
    assert stat.S_IMODE(log.path.stat().st_mode) == 0o600
    assert log.find("abcd1234").title == "x"
    with pytest.raises(KeyError):
        log.find("zzz")
    with pytest.raises(ValueError):
        log.append("explode", "t", "user")


def test_recurring_generation(tmp_path: Path) -> None:
    (tmp_path / "recurring.toml").write_text(
        '[[template]]\nid = "weekly"\ntitle = "週報"\nrrule = "FREQ=WEEKLY;BYDAY=FR"\nlead_days = 4\nimportance = "high"\n'
        '[[template]]\nid = "monthly"\ntitle = "経費"\nrrule = "FREQ=MONTHLY;BYMONTHDAY=25"\nlead_days = 3\n',
        encoding="utf-8",
    )
    log = TaskLog(tmp_path)
    templates = load_templates(tmp_path)
    assert generate(log, templates, date(2026, 11, 24)) == 3  # 11/20 の回（遡り）・11/27 の週報・11/25 の経費
    tasks = log.tasks()
    assert tasks[instance_id("weekly", date(2026, 11, 27))].importance == "high"
    assert tasks[instance_id("monthly", date(2026, 11, 25))].kind == "recurring"
    log.append("complete", instance_id("weekly", date(2026, 11, 27)), "user")
    assert generate(log, templates, date(2026, 11, 24)) == 0  # 済んだ回も作り直さない


def test_recurring_rejects_bad_templates(tmp_path: Path) -> None:
    (tmp_path / "recurring.toml").write_text('[[template]]\nid = "x"\ntitle = "t"\nrrule = "FREQ=NEVER"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_templates(tmp_path)


def test_parse_due() -> None:
    today = date(2026, 11, 23)
    assert parse_due("today", today) == "2026-11-23" and parse_due("+3", today) == "2026-11-26"
    assert parse_due("2026-12-01T10:00", today) == "2026-12-01T10:00"
    with pytest.raises(SystemExit):
        parse_due("来週", today)


def test_briefing_task_sections() -> None:
    events = [
        _ev("create", "o", title="期限切れの書類", due="2026-11-20", importance="high"),
        _ev("create", "w", title="今週の準備", due="2026-11-27"),
        _ev("create", "r", title="週報", kind="recurring", due="2026-11-27"),
        _ev("create", "p", title="申請書", kind="long", due="2027-01-10"),
        _ev("create", "c1", title="草稿", parent_id="p", due="2026-12-01"),
        _ev("create", "c2", title="予算", parent_id="p"),
        _ev("complete", "c2"),
        _ev("create", "wait", title="返事待ち"),
        _ev("update", "wait", status="waiting"),
        _ev("create", "z", title="先送り", due="2026-11-23"),
        _ev("snooze", "z", until="2026-11-30"),
    ]
    b = build_briefing(Store.memory(), set(), now=NOW, tasks=replay(events))
    assert [x[0] for x in b.tasks_urgent] == ["● ［期限切れ］ ［重要］ 期限切れの書類（期限 2026-11-20）"]
    assert b.tasks_urgent[0][1] == "overdue"
    assert len(b.tasks_week) == 1 and len(b.tasks_recurring) == 1 and len(b.tasks_waiting) == 1
    assert "進み 1/2、次の一手: 草稿" in b.tasks_long[0][0]
    text, page = render_text(b), render_html(b)
    assert "■ 期限切れと今すぐのタスク" in text and "先送り" not in text
    assert "#c62828" in page  # 期限切れは赤


def test_briefing_shows_new_undated_tasks_and_counts_the_rest() -> None:
    events = [
        _ev("create", "old", title="前からある", ts="2026-11-01T10:00:00+09:00"),
        {"ts": "2026-11-23T08:00:00+09:00", "op": "create", "task_id": "new", "actor": "llm:extract-v1",
         "fields": {"title": "返信する", "source": {"type": "mail", "kind": "reply", "from": "山田", "subject": "相談"}}},
    ]
    b = build_briefing(Store.memory(), set(), now=NOW, tasks=replay(events))  # 前回のブリーフィングが無いので 24 時間前から
    assert b.tasks_new == [("● ［期限なし］ 返信する ← 山田「相談」", "none")]
    assert b.tasks_other == 1
