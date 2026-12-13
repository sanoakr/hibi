"""今日の画面の「ひと目で分かる」部分（design.md §9）：要確認の帯と、今日の予定の時間軸。

画面のテンプレートは、ここで作った値を並べるだけにする（位置や重なりの計算をテンプレートに書かない）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Sequence

from hibi.brief import Briefing, EventLine

# 時間軸に出す時（予定の無い前後は出さず、間の長い空きは細い行に畳む）
DAY_START_HOUR = 8  # 今の時刻を時間軸に入れるのは、この時から
DAY_END_HOUR = 20  # この時まで
GAP_FOLD_MIN_HOURS = 2  # 予定の間の空きがこの時間以上なら畳む
GAP_UNITS = 0.5  # 畳んだ空きの行の高さ（1 時間の何倍か）
MINUTES_PER_HOUR = 60
HOURS_PER_DAY = 24

# 要確認の帯の強さ（CSS の chip-<level>）。error ＞ overdue ＞ now ＞ info
LEVEL_ERROR = "error"
LEVEL_OVERDUE = "overdue"
LEVEL_NOW = "now"
LEVEL_INFO = "info"


@dataclass(frozen=True)
class Chip:
    """要確認の帯の 1 つ。押すと anchor の欄へ飛ぶ。"""
    label: str
    count: int
    level: str
    anchor: str
    mark: str


@dataclass(frozen=True)
class Block:
    """時間軸の 1 つの予定。位置は時間軸の高さに対する百分率。"""
    summary: str
    time: str
    top: float
    height: float
    lane: int
    lanes: int
    proposal: bool
    free: bool
    conflict: bool


@dataclass(frozen=True)
class Gap:
    """畳んだ空き（予定の無い、続いた時間）。位置は百分率。"""
    label: str
    top: float
    height: float


@dataclass
class Timeline:
    units: float = 0.0  # 時間軸の高さ（1 時間の何倍か）
    hours: list[tuple[int, float]] = field(default_factory=list)  # 目盛り（時と、その位置の百分率）
    gaps: list[Gap] = field(default_factory=list)
    all_day: list[str] = field(default_factory=list)
    blocks: list[Block] = field(default_factory=list)
    now_top: float | None = None  # 今の時刻の線（時間軸の中のときだけ）


def _minutes(moment: datetime, day: date) -> int:
    """その日の 0 時からの分。前の日に始まる予定は 0、次の日に終わる予定は 24 時にそろえる。"""
    if moment.date() < day:
        return 0
    if moment.date() > day:
        return HOURS_PER_DAY * MINUTES_PER_HOUR
    return moment.hour * MINUTES_PER_HOUR + moment.minute


def _busy(e: EventLine) -> bool:
    """重なりを数える予定（提案と「空き」の印の予定は数えない）。"""
    return not e.proposal and not e.free


@dataclass(frozen=True)
class _Segment:
    """時間軸の 1 区間（分）と、その高さ（1 時間の何倍か）。folded は畳んだ空き。"""
    start: int
    end: int
    units: float
    folded: bool


def _segments(spans: Sequence[tuple[int, int]], now_minute: int | None) -> list[_Segment]:
    """予定（と今の時刻）がかかる時だけを並べ、間の長い空きを畳む。"""
    shown: set[int] = set()
    for s, e in spans:
        shown.update(range(s // MINUTES_PER_HOUR, -(-e // MINUTES_PER_HOUR)))
    if now_minute is not None and DAY_START_HOUR * MINUTES_PER_HOUR <= now_minute < DAY_END_HOUR * MINUTES_PER_HOUR:
        shown.add(now_minute // MINUTES_PER_HOUR)
    hours = sorted(shown)
    segments: list[_Segment] = []
    for h in hours:
        prev = segments[-1].end // MINUTES_PER_HOUR if segments else h
        gap = h - prev
        if 0 < gap < GAP_FOLD_MIN_HOURS:
            segments.append(_Segment(prev * MINUTES_PER_HOUR, h * MINUTES_PER_HOUR, gap, False))
        elif gap >= GAP_FOLD_MIN_HOURS:
            segments.append(_Segment(prev * MINUTES_PER_HOUR, h * MINUTES_PER_HOUR, GAP_UNITS, True))
        segments.append(_Segment(h * MINUTES_PER_HOUR, (h + 1) * MINUTES_PER_HOUR, 1, False))
    return segments


class _Axis:
    """分を、時間軸の上の位置（百分率）に変える。畳んだ空きの中は縮めて写す。"""

    def __init__(self, segments: list[_Segment]) -> None:
        self.segments = segments
        self.units = sum(seg.units for seg in segments)

    def pos(self, minute: int) -> float:
        before = 0.0
        for seg in self.segments:
            if minute <= seg.end:
                inside = max(0, minute - seg.start) / (seg.end - seg.start) * seg.units
                return (before + inside) / self.units * 100
            before += seg.units
        return 100.0

    def contains(self, minute: int) -> bool:
        return bool(self.segments) and self.segments[0].start <= minute <= self.segments[-1].end


def timeline(events: Sequence[EventLine], day: date, now: datetime | None = None) -> Timeline:
    """今日の予定を時間軸に並べる。重なる予定は横に並べ（lane）、確定の予定同士の重なりに印を付ける。

    予定の無い前後の時は出さず、予定の間の GAP_FOLD_MIN_HOURS 時間以上の空きは細い行に畳む。
    今の時刻が DAY_START_HOUR〜DAY_END_HOUR のあいだなら、その時も出す。
    """
    timed = sorted((e for e in events if not e.all_day), key=lambda e: (e.start, e.end))
    spans = [(_minutes(e.start, day), max(_minutes(e.end, day), _minutes(e.start, day) + 1)) for e in timed]
    now_minute = _minutes(now, day) if now is not None and now.date() == day else None
    tl = Timeline(all_day=[e.summary or "（件名なし）" for e in events if e.all_day])
    if not spans:
        return tl
    segments = _segments(spans, now_minute)
    axis = _Axis(segments)
    tl.units = axis.units
    for seg in segments:
        if seg.folded:
            hours = (seg.end - seg.start) // MINUTES_PER_HOUR
            tl.gaps.append(Gap(f"空き {hours} 時間", axis.pos(seg.start), seg.units / axis.units * 100))
        elif (seg.end - seg.start) == MINUTES_PER_HOUR:
            tl.hours.append((seg.start // MINUTES_PER_HOUR, axis.pos(seg.start)))
        else:
            # 畳まない短い空き（1 時間ずつ目盛りを付ける）
            for m in range(seg.start, seg.end, MINUTES_PER_HOUR):
                tl.hours.append((m // MINUTES_PER_HOUR, axis.pos(m)))
    # 重なりの塊ごとに、空いている最初の列に置く
    clusters: list[list[int]] = []
    cluster_end = -1
    for i, (s, e) in enumerate(spans):
        if s >= cluster_end:
            clusters.append([])
        clusters[-1].append(i)
        cluster_end = max(cluster_end, e)
    for members in clusters:
        lane_ends: list[int] = []
        lanes: dict[int, int] = {}
        for i in members:
            s, e = spans[i]
            lane = next((n for n, end in enumerate(lane_ends) if end <= s), len(lane_ends))
            if lane == len(lane_ends):
                lane_ends.append(e)
            else:
                lane_ends[lane] = e
            lanes[i] = lane
        for i in members:
            s, e = spans[i]
            ev = timed[i]
            conflict = _busy(ev) and any(
                j != i and _busy(timed[j]) and spans[j][0] < e and s < spans[j][1] for j in members
            )
            tl.blocks.append(Block(
                summary=ev.summary or "（件名なし）",
                time=f"{ev.start:%H:%M}–{ev.end:%H:%M}",
                top=axis.pos(s),
                height=axis.pos(e) - axis.pos(s),
                lane=lanes[i],
                lanes=len(lane_ends),
                proposal=ev.proposal,
                free=ev.free,
                conflict=conflict,
            ))
    if now_minute is not None and axis.contains(now_minute):
        tl.now_top = axis.pos(now_minute)
    return tl


def chips(b: Briefing, sections: Sequence[tuple[str, str, list[dict[str, Any]], int]]) -> list[Chip]:
    """要確認の帯。件数が 0 のものは出さない。強いものから並べる。"""
    today_rows = next((rows for key, _, rows, _ in sections if key == "today"), [])
    overdue = sum(1 for r in today_rows if r["urgency"] == "overdue")
    first_ai = b.ai_days[0] if b.ai_days else None
    items = [
        Chip("警告", len(b.warnings), LEVEL_ERROR, "warnings", "⚠"),
        Chip("予定の重複", len(b.conflicts), LEVEL_ERROR, "schedule", "⧉"),
        Chip("送れなかったメール", len(b.undelivered), LEVEL_ERROR, "mail", "✉"),
        Chip("期限切れ", overdue, LEVEL_OVERDUE, "tasks-today", "●"),
        Chip("今日のタスク", len(today_rows) - overdue, LEVEL_NOW, "tasks-today", "●"),
        Chip("返事待ち", len(first_ai.pending) if first_ai else 0, LEVEL_INFO, "ai", "↩"),
        Chip("確認したい決定", len(first_ai.decisions) if first_ai else 0, LEVEL_INFO, "ai", "?"),
        Chip("未登録の招待", len(b.invites), LEVEL_INFO, "invites", "＋"),
    ]
    return [c for c in items if c.count > 0]
