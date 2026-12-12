"""今日の画面の要確認の帯と予定の時間軸の試験（合成データのみ）。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from hibi.brief import Briefing, EventLine
from hibi.web.overview import DAY_END_HOUR, DAY_START_HOUR, chips, timeline

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 13)


def _ev(start: str, end: str, summary: str = "x", proposal: bool = False, free: bool = False, all_day: bool = False) -> EventLine:
    s = datetime.fromisoformat(f"2026-12-13T{start}").replace(tzinfo=JST)
    e = datetime.fromisoformat(f"2026-12-13T{end}").replace(tzinfo=JST)
    return EventLine(start=s, end=e, all_day=all_day, summary=summary, proposal=proposal, free=free)


def test_timeline_places_events_and_marks_conflicts() -> None:
    tl = timeline([_ev("13:00", "14:30", "会議"), _ev("14:00", "15:00", "MTG"), _ev("16:00", "17:00", "面談")], DAY)
    assert (tl.start_hour, tl.end_hour) == (DAY_START_HOUR, DAY_END_HOUR)
    a, b, c = tl.blocks
    # 重なる 2 つは横に並び、両方に重複の印。離れた予定は 1 列で印なし
    assert (a.lane, b.lane, a.lanes, b.lanes) == (0, 1, 2, 2) and a.conflict and b.conflict
    assert (c.lane, c.lanes, c.conflict) == (0, 1, False)
    span = (DAY_END_HOUR - DAY_START_HOUR) * 60
    assert abs(a.top - (13 - DAY_START_HOUR) * 60 / span * 100) < 1e-9 and abs(a.height - 90 / span * 100) < 1e-9


def test_timeline_proposals_and_free_do_not_conflict() -> None:
    tl = timeline([_ev("10:00", "11:00", "ゼミ"), _ev("10:30", "11:30", "作業", proposal=True), _ev("10:00", "12:00", "空き", free=True)], DAY)
    assert not any(blk.conflict for blk in tl.blocks)
    assert [blk.lanes for blk in tl.blocks] == [3, 3, 3]


def test_timeline_widens_range_all_day_and_now_line() -> None:
    now = datetime(2026, 12, 13, 12, 0, tzinfo=JST)
    tl = timeline([_ev("07:15", "08:00"), _ev("20:30", "21:10"), _ev("00:00", "00:00", "準備日", all_day=True)], DAY, now)
    assert (tl.start_hour, tl.end_hour) == (7, 22)
    assert tl.all_day == ["準備日"] and len(tl.blocks) == 2
    assert tl.now_top is not None and abs(tl.now_top - (12 - 7) / 15 * 100) < 1e-9
    assert timeline([], DAY, now + timedelta(days=1)).now_top is None  # 別の日には今の線を引かない


def test_chips_count_only_what_needs_attention() -> None:
    b = Briefing(day=DAY, since=datetime(2026, 12, 12, 6, 30, tzinfo=JST), warnings=["取り込みの失敗"], conflicts=["13:00 と 14:00"])
    sections = [("today", "今日", [{"urgency": "overdue"}, {"urgency": "now"}, {"urgency": "now"}], 1),
                ("tomorrow", "明日", [{"urgency": "near"}], 2)]
    got = {c.label: (c.count, c.level, c.anchor) for c in chips(b, sections)}
    assert got == {"警告": (1, "error", "warnings"), "予定の重複": (1, "error", "schedule"),
                   "期限切れ": (1, "overdue", "tasks-today"), "今日のタスク": (2, "now", "tasks-today")}
    assert chips(Briefing(day=DAY, since=b.since), []) == []
