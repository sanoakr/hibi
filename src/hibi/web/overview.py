"""今日の画面の「ひと目で分かる」部分（design.md §9）：要確認の帯と、今日の予定の時間軸。

画面のテンプレートは、ここで作った値を並べるだけにする（位置や重なりの計算をテンプレートに書かない）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Sequence

from hibi.brief import Briefing, EventLine

# 時間軸の既定の範囲（予定がはみ出すときだけ広げる）
DAY_START_HOUR = 8
DAY_END_HOUR = 20
MINUTES_PER_HOUR = 60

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
    """時間軸の 1 つの予定。位置は範囲に対する百分率。"""
    summary: str
    time: str
    top: float
    height: float
    lane: int
    lanes: int
    proposal: bool
    free: bool
    conflict: bool


@dataclass
class Timeline:
    start_hour: int
    end_hour: int
    all_day: list[str] = field(default_factory=list)
    blocks: list[Block] = field(default_factory=list)
    now_top: float | None = None  # 今の時刻の線（今日の範囲の中のときだけ）

    @property
    def hours(self) -> list[tuple[int, float]]:
        """目盛り（時と、その位置の百分率）。"""
        span = self.end_hour - self.start_hour
        return [(h, (h - self.start_hour) / span * 100) for h in range(self.start_hour, self.end_hour)]


def _minutes(moment: datetime, day: date) -> int:
    """その日の 0 時からの分。前の日に始まる予定は 0、次の日に終わる予定は 24 時にそろえる。"""
    if moment.date() < day:
        return 0
    if moment.date() > day:
        return 24 * MINUTES_PER_HOUR
    return moment.hour * MINUTES_PER_HOUR + moment.minute


def _busy(e: EventLine) -> bool:
    """重なりを数える予定（提案と「空き」の印の予定は数えない）。"""
    return not e.proposal and not e.free


def timeline(events: Sequence[EventLine], day: date, now: datetime | None = None) -> Timeline:
    """今日の予定を時間軸に並べる。重なる予定は横に並べ（lane）、確定の予定同士の重なりに印を付ける。"""
    timed = sorted((e for e in events if not e.all_day), key=lambda e: (e.start, e.end))
    spans = [(_minutes(e.start, day), max(_minutes(e.end, day), _minutes(e.start, day) + 1)) for e in timed]
    start_hour = min([DAY_START_HOUR] + [s // MINUTES_PER_HOUR for s, _ in spans])
    end_hour = max([DAY_END_HOUR] + [-(-e // MINUTES_PER_HOUR) for _, e in spans])
    total = (end_hour - start_hour) * MINUTES_PER_HOUR
    origin = start_hour * MINUTES_PER_HOUR

    tl = Timeline(start_hour=start_hour, end_hour=end_hour, all_day=[e.summary or "（件名なし）" for e in events if e.all_day])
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
                top=(s - origin) / total * 100,
                height=(e - s) / total * 100,
                lane=lanes[i],
                lanes=len(lane_ends),
                proposal=ev.proposal,
                free=ev.free,
                conflict=conflict,
            ))
    if now is not None and now.date() == day:
        m = _minutes(now, day)
        if origin <= m <= origin + total:
            tl.now_top = (m - origin) / total * 100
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
