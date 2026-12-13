"""今日の画面の要確認の帯と予定の時間軸の試験（合成データのみ）。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from hibi.brief import Briefing, EventLine
from hibi.web.overview import GAP_UNITS, chips, timeline

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 13)


def _ev(start: str, end: str, summary: str = "x", proposal: bool = False, free: bool = False, all_day: bool = False) -> EventLine:
    s = datetime.fromisoformat(f"2026-12-13T{start}").replace(tzinfo=JST)
    e = datetime.fromisoformat(f"2026-12-13T{end}").replace(tzinfo=JST)
    return EventLine(start=s, end=e, all_day=all_day, summary=summary, proposal=proposal, free=free)


def test_timeline_places_events_and_marks_conflicts() -> None:
    tl = timeline([_ev("13:00", "14:30", "会議"), _ev("14:00", "15:00", "MTG"), _ev("16:00", "17:00", "面談")], DAY)
    # 予定のかかる 13〜17 時だけを出す（15 時の 1 時間の空きは畳まない）
    assert tl.units == 4 and [h for h, _ in tl.hours] == [13, 14, 15, 16] and tl.gaps == []
    a, b, c = tl.blocks
    # 重なる 2 つは横に並び、両方に重複の印。離れた予定は 1 列で印なし
    assert (a.lane, b.lane, a.lanes, b.lanes) == (0, 1, 2, 2) and a.conflict and b.conflict
    assert (c.lane, c.lanes, c.conflict) == (0, 1, False)
    assert abs(a.top) < 1e-9 and abs(a.height - 1.5 / 4 * 100) < 1e-9
    assert abs(c.top - 3 / 4 * 100) < 1e-9


def test_timeline_folds_long_gaps_and_trims_empty_edges() -> None:
    tl = timeline([_ev("09:00", "10:00", "授業"), _ev("13:30", "16:00", "セミナー")], DAY)
    # 10〜13 時の 3 時間の空きは細い行に畳む。8 時台や 16 時以降は出さない
    assert [h for h, _ in tl.hours] == [9, 13, 14, 15]
    assert tl.units == 4 + GAP_UNITS and [g.label for g in tl.gaps] == ["空き 3 時間"]
    first, second = tl.blocks
    assert abs(first.top) < 1e-9 and abs(tl.gaps[0].top - first.height) < 1e-9
    assert abs(second.top - (1 + GAP_UNITS + 0.5) / tl.units * 100) < 1e-9
    assert abs(second.top + second.height - 100) < 1e-9


def test_timeline_proposals_and_free_do_not_conflict() -> None:
    tl = timeline([_ev("10:00", "11:00", "ゼミ"), _ev("10:30", "11:30", "作業", proposal=True), _ev("10:00", "12:00", "空き", free=True)], DAY)
    assert not any(blk.conflict for blk in tl.blocks)
    assert [blk.lanes for blk in tl.blocks] == [3, 3, 3]


def test_timeline_all_day_and_now_line() -> None:
    now = datetime(2026, 12, 13, 12, 0, tzinfo=JST)
    tl = timeline([_ev("07:15", "08:00"), _ev("20:30", "21:10"), _ev("00:00", "00:00", "準備日", all_day=True)], DAY, now)
    # 今の時刻（12 時）の時も出し、前後の空きは畳む
    assert [h for h, _ in tl.hours] == [7, 12, 20, 21] and len(tl.gaps) == 2
    assert tl.all_day == ["準備日"] and len(tl.blocks) == 2
    assert tl.now_top is not None and abs(tl.now_top - (1 + GAP_UNITS) / tl.units * 100) < 1e-9
    # 夜（20 時以降）は今の時刻の時を足さず、予定の範囲の外なら線も引かない
    late = timeline([_ev("13:00", "14:00")], DAY, datetime(2026, 12, 13, 22, 0, tzinfo=JST))
    assert late.units == 1 and late.now_top is None
    assert timeline([], DAY, now + timedelta(days=1)).now_top is None  # 別の日には今の線を引かない


def test_chips_count_only_what_needs_attention() -> None:
    b = Briefing(day=DAY, since=datetime(2026, 12, 12, 6, 30, tzinfo=JST), warnings=["取り込みの失敗"], conflicts=["13:00 と 14:00"])
    sections = [("today", "今日", [{"urgency": "overdue"}, {"urgency": "now"}, {"urgency": "now"}], 1),
                ("tomorrow", "明日", [{"urgency": "near"}], 2)]
    got = {c.label: (c.count, c.level, c.anchor) for c in chips(b, sections)}
    assert got == {"警告": (1, "error", "warnings"), "予定の重複": (1, "error", "schedule"),
                   "期限切れ": (1, "overdue", "tasks-today"), "今日のタスク": (2, "now", "tasks-today")}
    assert chips(Briefing(day=DAY, since=b.since), []) == []
