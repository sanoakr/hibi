"""本カレンダーへの書き込みの試験（偽のカレンダー、合成データのみ）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from hibi import tools
from hibi.calendar import write as cw
from hibi.calendar.gcal import HIBI_ID_KEY, WriteNotAllowed
from hibi.store import Store

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 23, 9, 0, tzinfo=JST)
MAIN = "me@example.com"


class FakeCal:
    def __init__(self, role: str = "writer") -> None:
        self.role = role
        self.events: dict[str, dict[str, Any]] = {}
        self.writable: set[str] = set()
        self.foreign = {"id": "foreign", "summary": "本人の予定", "start": {"dateTime": "2026-11-25T10:00:00+09:00"}, "end": {"dateTime": "2026-11-25T11:00:00+09:00"}}
        self.events["foreign"] = self.foreign

    def access_role(self, cid: str) -> str:
        return self.role

    def allow_write(self, cid: str) -> None:
        self.writable.add(cid)

    def _hid(self, ev: dict[str, Any]) -> str | None:
        return (ev.get("extendedProperties") or {}).get("private", {}).get(HIBI_ID_KEY)

    def get_event(self, cid: str, eid: str) -> dict[str, Any]:
        return json.loads(json.dumps(self.events[eid]))

    def insert_event(self, cid: str, event: dict[str, Any], hibi_id: str) -> tuple[dict[str, Any], bool]:
        assert cid in self.writable and "attendees" not in event
        for ev in self.events.values():
            if self._hid(ev) == hibi_id:
                return ev, False
        ev = {"id": f"ev{len(self.events) + 1}", **event, "extendedProperties": {"private": {HIBI_ID_KEY: hibi_id}}}
        self.events[ev["id"]] = ev
        return ev, True

    def patch_event(self, cid: str, eid: str, fields: dict[str, Any]) -> dict[str, Any]:
        if not self._hid(self.events[eid]):
            raise WriteNotAllowed("hibi が作っていない予定は変えません")
        self.events[eid].update(fields)
        return self.events[eid]

    def delete_event(self, cid: str, eid: str) -> None:
        if not self._hid(self.events[eid]):
            raise WriteNotAllowed("hibi が作っていない予定は消しません")
        del self.events[eid]


def _home(tmp_path: Path, write: bool = True) -> Path:
    cal = f'[calendar]\nread = ["{MAIN}"]\nshare_with = "{MAIN}"\n' + (f'write = "{MAIN}"\n' if write else "")
    (tmp_path / "accounts.toml").write_text(cal, encoding="utf-8")
    store = Store.open(tmp_path)
    store.conn.execute("INSERT INTO calendar_events (calendar_id, event_id, summary, start, end, all_day, fetched_at) VALUES (?,?,?,?,?,?,?)",
                       (MAIN, "x1", "既存の会議", "2026-11-25T10:30:00+09:00", "2026-11-25T11:30:00+09:00", 0, "x"))
    store.conn.commit()
    store.close()
    return tmp_path


ARGS = {"summary": "打ち合わせ", "start": "2026-11-25T10:00", "end": "2026-11-25T11:00"}


def test_token_binds_to_arguments_and_expires(tmp_path: Path) -> None:
    token = cw.make_token(tmp_path, "create", ARGS, now_ts=1000)
    cw.verify_token(tmp_path, "create", ARGS, token, now_ts=1100)
    with pytest.raises(cw.ConfirmError):
        cw.verify_token(tmp_path, "create", {**ARGS, "end": "2026-11-25T12:00"}, token, now_ts=1100)  # 内容が違う
    with pytest.raises(cw.ConfirmError):
        cw.verify_token(tmp_path, "delete", ARGS, token, now_ts=1100)  # 操作が違う
    with pytest.raises(cw.ConfirmError):
        cw.verify_token(tmp_path, "create", ARGS, token, now_ts=1000 + cw.TOKEN_TTL_S + 1)  # 期限切れ
    with pytest.raises(cw.ConfirmError):
        cw.verify_token(tmp_path, "create", ARGS, "garbage", now_ts=1100)


def test_two_step_create_then_undo(tmp_path: Path) -> None:
    home = _home(tmp_path)
    cal = FakeCal()
    factory = lambda h: cal  # noqa: E731
    first = tools.calendar_write(home, NOW, "create", dict(ARGS), None, factory)  # type: ignore[arg-type]
    assert first["executed"] is False and cal.events.keys() == {"foreign"}  # 下見だけで、何も書かない
    assert first["conflicts"] == ["11/25 10:30–11:30 既存の会議"] and first["confirm_token"]
    with pytest.raises(ValueError):  # 内容を変えた呼び直しは通らない
        tools.calendar_write(home, NOW, "create", {**ARGS, "summary": "別件"}, first["confirm_token"], factory)  # type: ignore[arg-type]
    done = tools.calendar_write(home, NOW, "create", dict(ARGS), first["confirm_token"], factory)  # type: ignore[arg-type]
    assert done["executed"] and done["created"] and len(cal.events) == 2
    again = tools.calendar_write(home, NOW, "create", dict(ARGS), first["confirm_token"], factory)  # type: ignore[arg-type]
    assert not again["created"] and len(cal.events) == 2  # 二重に作らない
    log = [json.loads(line) for line in (home / "calendar-writes.jsonl").read_text().splitlines()]
    assert [r["action"] for r in log] == ["main_create"] and log[0]["id"] == done["undo_id"]
    assert cw.undo(home, cal, done["undo_id"]).startswith("作った予定を消しました") and set(cal.events) == {"foreign"}  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        cw.undo(home, cal, done["undo_id"])  # type: ignore[arg-type]  # 二度は取り消せない


def test_update_delete_only_hibi_events_and_undo_restores(tmp_path: Path) -> None:
    home = _home(tmp_path)
    cal = FakeCal()
    factory = lambda h: cal  # noqa: E731

    def run(action: str, args: dict[str, Any]) -> dict[str, Any]:
        token = tools.calendar_write(home, NOW, action, args, None, factory)["confirm_token"]  # type: ignore[arg-type]
        return tools.calendar_write(home, NOW, action, args, token, factory)  # type: ignore[arg-type]

    made = run("create", dict(ARGS))
    upd = run("update", {"event_id": made["event_id"], "summary": "打ち合わせ（改）", "location": "A 棟"})
    assert cal.events[made["event_id"]]["summary"] == "打ち合わせ（改）"
    cw.undo(home, cal, upd["undo_id"])  # type: ignore[arg-type]
    assert cal.events[made["event_id"]]["summary"] == "打ち合わせ"
    deleted = run("delete", {"event_id": made["event_id"]})
    assert made["event_id"] not in cal.events
    cw.undo(home, cal, deleted["undo_id"])  # type: ignore[arg-type]
    assert any(e.get("summary") == "打ち合わせ" for e in cal.events.values())  # 作り直した
    for action, args in (("update", {"event_id": "foreign", "summary": "x"}), ("delete", {"event_id": "foreign"})):
        with pytest.raises(ValueError):  # 本人の予定には触れない
            run(action, args)
    assert "foreign" in cal.events


def test_promote_moves_a_proposal_to_main(tmp_path: Path) -> None:
    home = _home(tmp_path)
    cal = FakeCal()
    cal.events["p1"] = {"id": "p1", "summary": "［作業］論文", "start": {"dateTime": "2026-11-25T14:00:00+09:00"}, "end": {"dateTime": "2026-11-25T16:00:00+09:00"},
                        "extendedProperties": {"private": {HIBI_ID_KEY: "work-a-1"}}}
    store = Store.open(home)
    store.set_meta("proposal_calendar_id", "prop")
    store.conn.commit()
    store.close()
    args = {"proposal_event_id": "p1"}
    factory = lambda h: cal  # noqa: E731
    token = tools.calendar_write(home, NOW, "promote", args, None, factory)["confirm_token"]  # type: ignore[arg-type]
    out = tools.calendar_write(home, NOW, "promote", args, token, factory)  # type: ignore[arg-type]
    assert out["created"] and "p1" not in cal.events
    assert [e["summary"] for e in cal.events.values() if e["id"] != "foreign"] == ["論文"]  # 接頭辞を外して写る


def test_refuses_without_permission(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="許されていません"):
        tools.calendar_write(_home(tmp_path, write=False), NOW, "create", dict(ARGS), None, lambda h: FakeCal())  # type: ignore[arg-type]
    (tmp_path / "ro").mkdir()
    home = _home(tmp_path / "ro")
    token = tools.calendar_write(home, NOW, "create", dict(ARGS), None, lambda h: FakeCal("reader"))["confirm_token"]  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="権限"):
        tools.calendar_write(home, NOW, "create", dict(ARGS), token, lambda h: FakeCal("reader"))  # type: ignore[arg-type]


def test_validation(tmp_path: Path) -> None:
    for action, args in (("explode", {}), ("create", {"start": "2026-11-25T10:00", "end": "2026-11-25T11:00"}), ("create", {**ARGS, "end": "2026-11-25T09:00"}),
                         ("create", {**ARGS, "start": "2026-11-01T10:00", "end": "2026-11-01T11:00"}), ("update", {"event_id": "e"}),
                         ("update", {"event_id": "e", "start": "2026-11-25T10:00"}), ("delete", {}), ("promote", {})):
        with pytest.raises(ValueError):
            cw.validate(action, args, NOW)


def test_write_to_a_second_calendar(tmp_path: Path) -> None:
    lecture = "lecture@group.calendar.google.com"
    home = _home(tmp_path)
    (home / "accounts.toml").write_text(
        f'[calendar]\nread = ["{MAIN}", "{lecture}"]\nshare_with = "{MAIN}"\nwrite = ["{MAIN}", "{lecture}"]\n', encoding="utf-8")
    cal = FakeCal()
    factory = lambda h: cal  # noqa: E731
    assert tools.calendar_write(home, NOW, "create", dict(ARGS), None, factory)["preview"]["calendar"] == MAIN  # type: ignore[arg-type]  # 既定は先頭
    args = {**ARGS, "calendar": lecture}
    token = tools.calendar_write(home, NOW, "create", args, None, factory)["confirm_token"]  # type: ignore[arg-type]
    done = tools.calendar_write(home, NOW, "create", args, token, factory)  # type: ignore[arg-type]
    assert done["created"] and lecture in cal.writable
    with pytest.raises(ValueError, match="write に入れた"):  # 許していないカレンダーには書かない
        tools.calendar_write(home, NOW, "create", {**ARGS, "calendar": "other@example.com"}, None, factory)  # type: ignore[arg-type]
