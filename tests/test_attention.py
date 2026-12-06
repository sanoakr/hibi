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
