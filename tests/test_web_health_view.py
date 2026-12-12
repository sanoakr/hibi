"""状態の画面の信号と帯の試験（合成データのみ）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from hibi.web.health_view import COLLECT_STALE_MINUTES, FAIL, OK, RUNNING, WARN, summarize

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 13, 9, 0, tzinfo=JST)


def _run(minutes_ago: int, ok: int | None, detail: str = "") -> dict:
    return {"job": "collect", "started_at": (NOW - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds"), "ok": ok, "detail": detail}


def _check(days_ago: int, ok: bool, warning: str = "", detail: str = "") -> dict:
    ts = (NOW - timedelta(days=days_ago)).replace(hour=6, minute=15).isoformat(timespec="seconds")
    return {"ts": ts, "ok": ok, "checks": [{"name": "imap:x", "ok": ok, "warning": warning, "detail": detail}]}


def test_all_clear() -> None:
    runs = [_run(0, None), _run(15, 1), _run(30, 1)]  # 新しい順
    hv = summarize(runs, (NOW - timedelta(minutes=15)).isoformat(), [_check(0, True), _check(1, True)], NOW)
    assert hv.issues == []
    assert [c.state for c in hv.runs_strip] == [OK, OK, RUNNING]  # 古い順
    assert hv.last_ok_label == "12/13 08:45（15 分前）"
    assert [c.state for c in hv.checks_strip] == [OK, OK] and hv.check_problems == []


def test_failures_stale_collect_and_failed_check_are_issues() -> None:
    runs = [_run(0, 1), _run(15, 0, "IMAP: timeout"), _run(30, 1)]
    stale = (NOW - timedelta(minutes=COLLECT_STALE_MINUTES + 30)).isoformat()
    history = [_check(0, False, detail="smtp 拒否"), _check(1, True, warning="証明書の期限まで 18 日"), _check(2, True)]
    hv = summarize(runs, stale, history, NOW)
    assert len(hv.issues) == 3
    assert any("最後の成功が 1 時間前" in i for i in hv.issues)
    assert any("失敗 1 回" in i for i in hv.issues) and any("最新の点検" in i for i in hv.issues)
    assert [r["detail"] for r in hv.failed_runs] == ["IMAP: timeout"]
    assert [c.state for c in hv.checks_strip] == [OK, WARN, FAIL]
    assert [(failed, items) for _, failed, items in hv.check_problems] == [(True, ["imap:x: smtp 拒否"]), (False, ["imap:x: 証明書の期限まで 18 日"])]


def test_never_succeeded() -> None:
    hv = summarize([], None, [], NOW)
    assert hv.issues == ["取り込みが一度も成功していない"] and hv.last_ok_label == "なし"
