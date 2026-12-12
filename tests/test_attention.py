"""いま知らせる件（design.md §9.1）の試験。合成データのみ。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hibi import attention, tools
from hibi.cli import main
from hibi.config import ConfigError, NotifyConfig, parse_config
from hibi.store import Store
from hibi.tasks.log import TaskLog

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 3, 9, 52, tzinfo=JST)  # 木曜の朝
NO_QUIET = NotifyConfig(quiet=None)


def _event(home: Path, eid: str, summary: str, start: str, end: str, *, cal: str = "main", all_day: int = 0,
           transparency: str | None = None, status: str | None = None) -> None:
    store = Store.open(home)
    store.conn.execute(
        "INSERT INTO calendar_events (calendar_id, event_id, status, summary, start, end, all_day, transparency, fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (cal, eid, status, summary, start, end, all_day, transparency, "x"),
    )
    store.set_meta("proposal_calendar_id", "prop")
    store.conn.commit()
    store.close()


def _task(home: Path, tid: str, title: str, due: str | None, created: str = "2026-11-20T09:00:00+09:00", **fields: object) -> None:
    event = {"ts": created, "op": "create", "task_id": tid, "actor": "user", "fields": {"title": title, **({"due": due} if due else {}), **fields}}
    with (home / "task-events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def test_quiet_window_wraps_midnight() -> None:
    quiet = ((22, 0), (6, 30))
    assert attention.in_quiet(NOW.replace(hour=23), quiet)
    assert attention.in_quiet(NOW.replace(hour=6, minute=29), quiet)
    assert not attention.in_quiet(NOW.replace(hour=6, minute=30), quiet)
    assert not attention.in_quiet(NOW.replace(hour=21, minute=59), quiet)
    assert attention.in_quiet(NOW.replace(hour=13, minute=0), ((12, 0), (13, 30)))
    assert not attention.in_quiet(NOW.replace(hour=13, minute=30), ((12, 0), (13, 30)))
    assert not attention.in_quiet(NOW, None)


def test_event_soon_window_and_exclusions(tmp_path: Path) -> None:
    _event(tmp_path, "e1", "4年セミナー", "2026-12-03T10:00:00+09:00", "2026-12-03T11:30:00+09:00")  # 8 分後
    _event(tmp_path, "e2", "林セミナー", "2026-12-03T13:30:00+09:00", "2026-12-03T15:00:00+09:00")  # まだ先
    _event(tmp_path, "e3", "空きの予定", "2026-12-03T10:00:00+09:00", "2026-12-03T11:00:00+09:00", transparency="transparent")
    _event(tmp_path, "e4", "提案", "2026-12-03T10:00:00+09:00", "2026-12-03T11:00:00+09:00", cal="prop")
    _event(tmp_path, "e5", "終日", "2026-12-03", "2026-12-04", all_day=1)
    _event(tmp_path, "e6", "取り消し", "2026-12-03T10:00:00+09:00", "2026-12-03T11:00:00+09:00", status="cancelled")
    _event(tmp_path, "e7", "UTC で書かれた予定", "2026-12-03T00:55:00Z", "2026-12-03T01:30:00Z")  # 9:55 JST
    items = attention.pending(tmp_path, NOW, NO_QUIET)
    assert [i.title for i in items] == ["UTC で書かれた予定", "4年セミナー"]
    assert all(i.kind == "event_soon" and i.level == attention.URGENT for i in items)
    assert attention.pending(tmp_path, NOW.replace(hour=10, minute=1), NO_QUIET) == []  # 始まったら出さない


def test_urgent_tasks_once_per_day_and_new(tmp_path: Path) -> None:
    _task(tmp_path, "t-old", "Amazon返品の集荷準備", "2026-12-01T14:00")  # 期限切れ
    _task(tmp_path, "t-new", "採点の提出", "2026-12-03T12:00", created="2026-12-03T08:00:00+09:00")  # 今すぐ・新しい
    _task(tmp_path, "t-later", "来月の準備", "2027-01-20")
    _task(tmp_path, "t-snoozed", "先送り中", "2026-12-02", snooze_until="2026-12-10")
    items = {i.task_id: i for i in attention.pending(tmp_path, NOW, NO_QUIET)}
    assert set(items) == {"t-old", "t-new"}
    assert items["t-old"].kind == "task_now" and items["t-new"].kind == "new_urgent"
    assert items["t-old"].key == "task_now:t-old:2026-12-03"
    # 送ったら同じ日にはもう出ない。翌日は出る
    attention.ack(tmp_path, NOW, [i.key for i in items.values()], ref="slack:T1:C1:111.222")
    assert attention.pending(tmp_path, NOW, NO_QUIET) == []
    assert {i.task_id for i in attention.pending(tmp_path, NOW + timedelta(days=1), NO_QUIET)} == {"t-old", "t-new"}
    # 済ませたタスクは出ない
    TaskLog(tmp_path).append("complete", "t-old", "user")
    assert {i.task_id for i in attention.pending(tmp_path, NOW + timedelta(days=1), NO_QUIET)} == {"t-new"}


def test_health_alerts(tmp_path: Path) -> None:
    record = {"ts": "2026-12-03T06:15:00+09:00", "ok": False, "checks": [
        {"name": "imap:math", "ok": False, "detail": "", "warning": ""},
        {"name": "cert:smtp", "ok": True, "detail": "", "warning": "残り 10 日"},
        {"name": "calendar", "ok": True, "detail": "", "warning": ""},
    ]}
    (tmp_path / "health.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    titles = [i.title for i in attention.pending(tmp_path, NOW, NO_QUIET)]
    assert sorted(titles) == ["点検の失敗: imap:math", "点検の警告: cert:smtp"]
    assert attention.pending(tmp_path, NOW + timedelta(days=1), NO_QUIET) == []  # 前日の点検は出さない


def test_quiet_returns_nothing(tmp_path: Path) -> None:
    _task(tmp_path, "t1", "急ぎ", "2026-12-01")
    late = NOW.replace(hour=23)
    assert attention.pending(tmp_path, late, NotifyConfig()) == []
    assert len(attention.pending(tmp_path, late, NO_QUIET)) == 1


def test_ack_validation_and_lookup(tmp_path: Path) -> None:
    for bad in ([], ["no colon"], ["x" * 400], ["has space:x y"], ["k:1"] * 51):
        with pytest.raises(ValueError):
            attention.ack(tmp_path, NOW, bad)
    with pytest.raises(ValueError):
        attention.ack(tmp_path, NOW, ["task_now:t1:2026-12-03"], ref=" ")
    _task(tmp_path, "t1", "急ぎ", "2026-12-01")
    attention.ack(tmp_path, NOW, ["task_now:t1:2026-12-03", "event_soon:main:e1:2026-12-03T10:00:00+09:00"], ref="slack:T1:C1:1.2")
    found = attention.lookup(tmp_path, "slack:T1:C1:1.2")
    assert found["task_ids"] == ["t1"] and len(found["keys"]) == 2
    assert found["tasks"] == [{"id": "t1", "title": "急ぎ", "open": True}]
    assert attention.lookup(tmp_path, "slack:other")["keys"] == []
    assert oct((tmp_path / attention.NOTIFY_LOG_FILE_NAME).stat().st_mode & 0o777) == "0o600"


def test_tools_attention_detail_and_defaults(tmp_path: Path) -> None:
    _task(tmp_path, "t1", "採点の提出", "2026-12-02")
    out = tools.attention(tmp_path, NOW)  # accounts.toml なし → 既定（9:52 は静かな時間の外）
    assert out["count"] == 1 and out["items"][0]["title"] == "採点の提出" and out["items"][0]["label"] == "急ぎのタスク"
    (tmp_path / "accounts.toml").write_text('[notify]\ndetail = "count"\nquiet = ""\nlink = "https://example.org/hibi/ui/today"\n', encoding="utf-8")
    out = tools.attention(tmp_path, NOW.replace(hour=23))
    assert out["count"] == 1 and "title" not in out["items"][0] and out["link"].endswith("/today") and not out["quiet"]


def test_notify_config_parse() -> None:
    cfg = parse_config({"notify": {"quiet": "23:00-07:00", "event_lead_minutes": 15}}).notify
    assert cfg.quiet == ((23, 0), (7, 0)) and cfg.event_lead_minutes == 15 and cfg.detail == "title"
    assert parse_config({}).notify == NotifyConfig()
    for bad in ({"quiet": "25:00-06:00"}, {"quiet": "07:00-07:00"}, {"detail": "all"}, {"event_lead_minutes": 0},
                {"link": "ftp://x"}, {"quiet": 2200}):
        with pytest.raises(ConfigError):
            parse_config({"notify": bad})


def test_cli_precheck_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("HIBI_HOME", str(tmp_path))
    (tmp_path / "accounts.toml").write_text('[notify]\nquiet = ""\n', encoding="utf-8")
    assert main(["attention", "--precheck"]) == 1
    _task(tmp_path, "t1", "期限切れの件", "2026-01-01")
    assert main(["attention", "--precheck"]) == 0
    out = capsys.readouterr().out
    assert "1 件" in out and "期限切れの件" not in out  # precheck は件数だけ
    assert main(["attention", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["title"] == "期限切れの件"


def test_lookup_by_mark_in_text(tmp_path: Path) -> None:
    # ✅ の知らせの ref は送ったときの ref と形が違うので、投稿の本文の印から引く
    _task(tmp_path, "t-20261206-ab12cd34", "採点の提出", "2026-12-08")
    _task(tmp_path, "m-67df0011", "書類の返送", None)
    assert attention.task_mark("t-20261206-ab12cd34") == "[id:t-20261206-ab12cd34]"
    found = attention.lookup(tmp_path, ref="slack:T1:C1::1796204754.561359", text="採点の提出（12/8）\n[id:t-20261206-ab12cd34]")
    assert found["task_ids"] == ["t-20261206-ab12cd34"] and found["tasks"][0]["open"]
    found = attention.lookup(tmp_path, text="[id:m-67df0011] [id:m-67df0011] [id:t-unknown]")
    assert found["task_ids"] == ["m-67df0011"]  # 重複はまとめ、無いタスクは返さない
    assert attention.lookup(tmp_path, text="印なし")["task_ids"] == []
    for bad in ({}, {"ref": " ", "text": ""}, {"text": "x" * (attention.TEXT_MAX_CHARS + 1)}):
        with pytest.raises(ValueError):
            attention.lookup(tmp_path, **bad)


def test_item_carries_mark(tmp_path: Path) -> None:
    _task(tmp_path, "t1", "急ぎ", "2026-12-01")
    item = tools.attention(tmp_path, NOW)["items"][0]
    assert item["task_id"] == "t1" and item["mark"] == "[id:t1]"


# ── 提案（2026-12-13）：空き時間・動かない待ち・予定の前。時間帯と 1 日の上限 ──

def _kinds(items: list[attention.Item]) -> list[tuple[str, str]]:
    return [(i.kind, i.title) for i in items]


def test_focus_slot_suggests_most_urgent_task_at_gap_start(tmp_path: Path) -> None:
    _event(tmp_path, "e1", "ゼミ", "2026-12-03T09:00:00+09:00", "2026-12-03T09:45:00+09:00")
    _event(tmp_path, "e2", "会議", "2026-12-03T11:00:00+09:00", "2026-12-03T12:00:00+09:00")
    _task(tmp_path, "t1", "あとでいい", "2026-12-20")
    _task(tmp_path, "t2", "週内の締切", "2026-12-04")
    items = [i for i in attention.pending(tmp_path, NOW, NO_QUIET) if i.kind == "focus_slot"]  # 9:52、空きは 9:45 から
    assert _kinds(items) == [("focus_slot", "週内の締切")]
    assert items[0].key == "focus:2026-12-03:0945" and items[0].task_id == "t2" and items[0].level == attention.NORMAL
    assert items[0].note == "09:45–11:00 が空いています（あと 68 分）"
    # 空きが始まって 15 分を過ぎた・会議の最中・空きが 30 分ない ときは勧めない
    assert not [i for i in attention.pending(tmp_path, NOW.replace(hour=10, minute=5), NO_QUIET) if i.kind == "focus_slot"]
    assert not [i for i in attention.pending(tmp_path, NOW.replace(hour=9, minute=30), NO_QUIET) if i.kind == "focus_slot"]
    _event(tmp_path, "e3", "電話", "2026-12-03T10:15:00+09:00", "2026-12-03T10:30:00+09:00")
    assert not [i for i in attention.pending(tmp_path, NOW, NO_QUIET) if i.kind == "focus_slot"]


def test_focus_slot_falls_back_to_tasks_without_deadline(tmp_path: Path) -> None:
    _event(tmp_path, "e1", "ゼミ", "2026-12-03T09:00:00+09:00", "2026-12-03T09:45:00+09:00")
    _task(tmp_path, "t1", "期限なしの調べもの", None)
    items = [i for i in attention.pending(tmp_path, NOW, NO_QUIET) if i.kind == "focus_slot"]
    assert _kinds(items) == [("focus_slot", "期限なしの調べもの")] and items[0].when is None


def test_waiting_stale_once_until_it_moves(tmp_path: Path) -> None:
    _task(tmp_path, "w1", "返事を待つ", None, created="2026-11-28T09:00:00+09:00", status="waiting")
    _task(tmp_path, "w2", "昨日から待つ", None, created="2026-12-02T09:00:00+09:00", status="waiting")
    items = [i for i in attention.pending(tmp_path, NOW, NO_QUIET) if i.kind == "waiting_stale"]
    assert _kinds(items) == [("waiting_stale", "返事を待つ")] and items[0].note == "待ちのまま 5 日動いていません"
    attention.ack(tmp_path, NOW, [items[0].key])
    assert not [i for i in attention.pending(tmp_path, NOW + timedelta(hours=2), NO_QUIET) if i.kind == "waiting_stale"]


def test_meeting_prep_links_related_task_before_event(tmp_path: Path) -> None:
    _event(tmp_path, "e1", "中間発表のリハーサル", "2026-12-03T10:30:00+09:00", "2026-12-03T11:30:00+09:00")  # 38 分後
    _event(tmp_path, "e2", "研究室の掃除", "2026-12-03T10:40:00+09:00", "2026-12-03T11:00:00+09:00")
    _task(tmp_path, "t1", "中間発表のスライドを共有する", "2026-12-05")
    _task(tmp_path, "t2", "成績を入れる", "2026-12-05")
    items = [i for i in attention.pending(tmp_path, NOW, NO_QUIET) if i.kind == "meeting_prep"]
    assert _kinds(items) == [("meeting_prep", "中間発表のリハーサル")] and items[0].task_id == "t1"
    assert items[0].note == "10:30 開始。関係しそうなタスク：中間発表のスライドを共有する"
    # 10 分前を切ったら「まもなく予定」に任せる
    assert not [i for i in attention.pending(tmp_path, NOW.replace(hour=10, minute=22), NO_QUIET) if i.kind == "meeting_prep"]
    assert attention.common_length("中間発表のリハーサル", "中間発表のスライド") == 5


def test_suggestions_respect_hours_and_daily_cap(tmp_path: Path) -> None:
    _task(tmp_path, "w1", "返事を待つ", None, created="2026-11-28T09:00:00+09:00", status="waiting")
    _task(tmp_path, "w2", "別の返事を待つ", None, created="2026-11-27T09:00:00+09:00", status="waiting")
    assert len(attention.pending(tmp_path, NOW, NO_QUIET)) == 2
    assert attention.pending(tmp_path, NOW.replace(hour=8, minute=30), NO_QUIET) == []  # 提案の時間帯（9〜18 時）の外
    assert attention.pending(tmp_path, NOW, NotifyConfig(quiet=None, suggest_per_day=0)) == []
    one = NotifyConfig(quiet=None, suggest_per_day=1)
    first = attention.pending(tmp_path, NOW, one)
    assert len(first) == 1
    attention.ack(tmp_path, NOW, [first[0].key])
    assert attention.pending(tmp_path, NOW + timedelta(hours=1), one) == []  # 今日の上限に達した
    assert len(attention.pending(tmp_path, NOW + timedelta(days=1), one)) == 1  # 次の日はまた出る
    assert attention.suggestions_sent_today(tmp_path, NOW) == 1


def test_notify_config_suggest_and_quiet_default() -> None:
    cfg = parse_config({}).notify
    assert cfg.quiet == ((22, 0), (7, 0)) and cfg.suggest_per_day == 3 and cfg.suggest_hours == ((9, 0), (18, 0))
    assert attention.in_quiet(NOW.replace(hour=6, minute=45), cfg.quiet) and not attention.in_quiet(NOW.replace(hour=7), cfg.quiet)
    cfg = parse_config({"notify": {"suggest_per_day": 5, "suggest_hours": "08:30-19:00"}}).notify
    assert cfg.suggest_per_day == 5 and cfg.suggest_hours == ((8, 30), (19, 0))
    for bad in ({"suggest_per_day": 11}, {"suggest_per_day": True}, {"suggest_hours": "18:00-09:00"}, {"suggest_hours": "9-18"}):
        with pytest.raises(ConfigError):
            parse_config({"notify": bad})
