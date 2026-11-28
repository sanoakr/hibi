"""メールの締切を提案用カレンダーへ自動で置く試験（合成データのみ）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from hibi.config import ConfigError, DeadlineConfig, parse_config
from hibi.deadlines import eligible, read_ledger, run, slot
from hibi.tasks.model import Task

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 24, 10, 0, tzinfo=JST)
CFG = DeadlineConfig(enabled=True)


class FakeCal:
    def __init__(self) -> None:
        self.inserted: list[tuple[str, dict[str, Any], str]] = []
        self.writable: set[str] = set()

    def find_proposal_calendar(self) -> dict[str, str]:
        return {"id": "prop"}

    def allow_write(self, calendar_id: str) -> None:
        self.writable.add(calendar_id)

    def insert_event(self, calendar_id: str, event: dict[str, Any], hibi_id: str) -> tuple[dict[str, Any], bool]:
        assert calendar_id in self.writable and "attendees" not in event
        if any(h == hibi_id for _, _, h in self.inserted):
            return {"id": "ev1"}, False
        self.inserted.append((calendar_id, event, hibi_id))
        return {"id": f"ev{len(self.inserted)}"}, True


def _t(tid: str = "a", due: str = "2026-12-01", kind: str = "deadline", **kw: Any) -> Task:
    source = {"type": "mail", "kind": kind, "subject": "件名", "from": "差出人"}
    return Task(id=tid, title=f"締切 {tid}", due=due, source=source, **kw)


def test_eligibility() -> None:
    kinds = ("deadline",)
    assert eligible(_t(), kinds, NOW, set())
    assert not eligible(_t(kind="meeting"), kinds, NOW, set())  # kinds に無い種類
    assert not eligible(_t(kind="reply"), DeadlineConfig().kinds, NOW, set())  # 返信などは対象外
    assert eligible(_t(kind="meeting"), DeadlineConfig().kinds, NOW, set())  # 既定は締切と会議
    assert not eligible(_t(due="2026-11-20"), kinds, NOW, set())  # 過ぎた期限
    assert not eligible(_t(status="done"), kinds, NOW, set())
    assert not eligible(Task(id="x", title="x", due="2026-12-01"), kinds, NOW, set())  # メール由来でない
    assert not eligible(_t(), kinds, NOW, {("a", "2026-12-01")})  # もう置いた


def test_slot_ends_at_deadline() -> None:
    s, e = slot(_t(due="2026-12-01T17:00"), NOW)
    assert (s.hour, e.hour, e.day) == (16, 17, 1)
    s, e = slot(_t(due="2026-12-01"), NOW)  # 日付だけは 17 時で終わる
    assert (s.hour, e.hour) == (16, 17)
    s, e = slot(_t(due="2026-12-02T13:30", kind="meeting"), NOW)  # 会議は期限から始まる
    assert (s.hour, s.minute, e.hour, e.minute) == (13, 30, 14, 30)
    s, e = slot(_t(due="2026-12-02", kind="meeting"), NOW)
    assert (s.hour, e.hour) == (9, 10)


def test_run_proposes_once_and_not_again_after_user_deletes(tmp_path: Path) -> None:
    cal = FakeCal()
    tasks = {"a": _t("a"), "r": _t("r", kind="reply"), "old": _t("old", due="2026-11-20")}
    first = run(tmp_path, tasks, CFG, NOW, cal)  # type: ignore[arg-type]
    assert first.proposed == 1 and not first.errors
    assert cal.inserted[0][1]["summary"] == "［提案］締切 a" and "タスク a" in cal.inserted[0][1]["description"]
    assert read_ledger(tmp_path) == {("a", "2026-12-01")}
    cal.inserted.clear()  # 本人が提案を消した状態
    again = run(tmp_path, tasks, CFG, NOW, cal)  # type: ignore[arg-type]
    assert again.proposed == 0 and cal.inserted == []  # 置き直さない
    moved = run(tmp_path, {"a": _t("a", due="2026-12-02")}, CFG, NOW, cal)  # type: ignore[arg-type]
    assert moved.proposed == 1  # 期限が変われば、また置く


def test_meeting_is_included_by_default_and_can_be_excluded(tmp_path: Path) -> None:
    cal = FakeCal()
    run(tmp_path, {"m": _t("m", kind="meeting", due="2026-12-02T13:30")}, CFG, NOW, cal)  # type: ignore[arg-type]
    assert len(cal.inserted) == 1 and cal.inserted[0][1]["start"]["dateTime"].startswith("2026-12-02T13:30")
    only = FakeCal()
    run(tmp_path / "x", {"m": _t("m", kind="meeting")}, DeadlineConfig(enabled=True, kinds=("deadline",)), NOW, only)  # type: ignore[arg-type]
    assert only.inserted == []


def test_errors_are_reported_and_retried(tmp_path: Path) -> None:
    class Broken(FakeCal):
        def find_proposal_calendar(self) -> None:  # type: ignore[override]
            return None

    res = run(tmp_path, {"a": _t("a")}, CFG, NOW, Broken())  # type: ignore[arg-type]
    assert res.proposed == 0 and len(res.errors) == 1 and read_ledger(tmp_path) == set()


def test_config() -> None:
    assert not parse_config({}).deadlines.enabled
    assert parse_config({}).deadlines.kinds == ("deadline", "meeting")
    cfg = parse_config({"deadlines": {"enabled": True, "kinds": ["deadline"]}}).deadlines
    assert cfg.enabled and cfg.kinds == ("deadline",)
    for bad in ({"enabled": "yes"}, {"kinds": []}, {"kinds": ["reply"]}):
        with pytest.raises(ConfigError):
            parse_config({"deadlines": bad})
