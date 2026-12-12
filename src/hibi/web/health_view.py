"""状態の画面の「ひと目で分かる」部分（design.md §9）：先頭の信号、取り込みの実行の帯、点検の点の帯。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

# 取り込み（15 分ごと）の最後の成功が、これより古ければ要確認
COLLECT_STALE_MINUTES = 60
# 帯に並べる実行の時間の幅
RUN_WINDOW_HOURS = 24

OK = "ok"
FAIL = "fail"
RUNNING = "running"
WARN = "warn"


@dataclass(frozen=True)
class Cell:
    """帯の 1 つの四角（実行か点検の 1 回）。"""
    state: str
    label: str


@dataclass
class HealthView:
    issues: list[str] = field(default_factory=list)
    last_ok_label: str = "なし"
    runs_strip: list[Cell] = field(default_factory=list)  # 古い順
    failed_runs: list[Mapping[str, Any]] = field(default_factory=list)  # 新しい順
    checks_strip: list[Cell] = field(default_factory=list)  # 古い順
    check_problems: list[tuple[str, bool, list[str]]] = field(default_factory=list)  # (日時, 失敗か, 中身)


def _short(ts: str) -> str:
    """ISO の時刻を「12-13 06:15」に。"""
    return ts[5:16].replace("T", " ")


def _ago(then: datetime, now: datetime) -> str:
    minutes = int((now - then).total_seconds() // 60)
    if minutes < 60:
        return f"{minutes} 分前"
    if minutes < 48 * 60:
        return f"{minutes // 60} 時間前"
    return f"{minutes // (24 * 60)} 日前"


def _run_state(ok: Any) -> str:
    return OK if ok == 1 else FAIL if ok == 0 else RUNNING


def summarize(runs: Sequence[Mapping[str, Any]], last_ok: str | None, history: Sequence[Mapping[str, Any]], now: datetime) -> HealthView:
    """runs は新しい順（直近 RUN_WINDOW_HOURS 時間ぶん）、history は新しい順の点検の記録。"""
    hv = HealthView()
    if last_ok:
        then = datetime.fromisoformat(last_ok)
        then = then if then.tzinfo else then.replace(tzinfo=now.tzinfo)
        hv.last_ok_label = f"{then.astimezone(now.tzinfo):%m/%d %H:%M}（{_ago(then, now)}）"
        if now - then > timedelta(minutes=COLLECT_STALE_MINUTES):
            hv.issues.append(f"取り込みの最後の成功が {_ago(then, now)}")
    else:
        hv.issues.append("取り込みが一度も成功していない")

    for r in reversed(runs):
        state = _run_state(r["ok"])
        hv.runs_strip.append(Cell(state, f'{r["job"]} {_short(r["started_at"])} {"○" if state == OK else "×" if state == FAIL else "…"} {r["detail"] or ""}'.strip()))
    hv.failed_runs = [r for r in runs if r["ok"] == 0]
    if hv.failed_runs:
        hv.issues.append(f"直近 {RUN_WINDOW_HOURS} 時間の実行の失敗 {len(hv.failed_runs)} 回")

    for h in reversed(history):
        problems = [f'{c["name"]}: {c.get("warning") or c.get("detail") or ""}' for c in h.get("checks", [])
                    if (not c.get("ok")) or c.get("warning")]
        state = FAIL if not h.get("ok") else WARN if problems else OK
        hv.checks_strip.append(Cell(state, f'{_short(h["ts"])} {"、".join(problems) or "問題なし"}'))
        if problems:
            hv.check_problems.insert(0, (_short(h["ts"]), not h.get("ok"), problems))
    if history and not history[0].get("ok"):
        hv.issues.append(f'最新の点検（{_short(history[0]["ts"])}）が失敗')
    return hv
