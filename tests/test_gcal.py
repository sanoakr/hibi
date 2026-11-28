"""Google Calendar の窓口の試験。偽のセッションを使い、ネットワークには出ない（合成データのみ）。"""
from __future__ import annotations

import json
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from hibi.calendar.gcal import (
    CALENDAR_API,
    HIBI_ID_KEY,
    PROPOSAL_MARKER,
    CalendarError,
    GoogleCalendar,
    WriteNotAllowed,
    append_write_log,
)
from hibi.config import ConfigError, parse_config

PROPOSAL_ID = "proposal@group.calendar.google.com"
MAIN_ID = "me@example.com"


class FakeResponse:
    def __init__(self, status_code: int, body: Any = None) -> None:
        self.status_code = status_code
        self._body = body if body is not None else {}

    def json(self) -> Any:
        return self._body


class FakeSession:
    """呼び出しを記録し、決まった応答を返す。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.events: dict[str, dict[str, Any]] = {}
        self.calendars: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        assert url.startswith(CALENDAR_API + "/")
        path = url[len(CALENDAR_API) + 1 :]
        self.calls.append((method, path, kwargs))
        params = kwargs.get("params") or {}
        body = kwargs.get("json")
        if path == "users/me/calendarList" and method == "GET":
            return FakeResponse(200, {"items": self.calendars})
        if path == "users/me/calendarList" and method == "POST":
            return FakeResponse(409, {"error": {"message": "exists"}})
        if path.startswith("users/me/calendarList/") and method == "GET":
            return FakeResponse(200, {"id": MAIN_ID, "accessRole": "reader"})
        if path == "calendars" and method == "POST":
            created = {"id": PROPOSAL_ID, **body}
            self.calendars.append({**created, "accessRole": "owner"})
            return FakeResponse(200, created)
        if path.endswith("/acl") and method == "POST":
            return FakeResponse(200, {"id": "acl"})
        if path.endswith("/events") and method == "GET":
            if "privateExtendedProperty" in params:
                key, _, value = params["privateExtendedProperty"].partition("=")
                hits = [e for e in self.events.values() if e["extendedProperties"]["private"].get(key) == value]
                return FakeResponse(200, {"items": hits})
            if "pageToken" not in params:
                return FakeResponse(200, {"items": [{"start": {"date": "2026-11-22"}}], "nextPageToken": "p2"})
            return FakeResponse(200, {"items": [{"start": {"dateTime": "2026-11-23T10:00:00+09:00"}}]})
        if path.endswith("/events") and method == "POST":
            event = {"id": f"ev{len(self.events) + 1}", **body}
            self.events[event["id"]] = event
            return FakeResponse(200, event)
        if "/events/" in path:
            event_id = path.rsplit("/", 1)[1]
            if method == "GET":
                if event_id == "foreign":
                    return FakeResponse(200, {"id": "foreign"})
                return FakeResponse(200, self.events[event_id])
            if method == "DELETE":
                self.events.pop(event_id, None)
                return FakeResponse(204)
        return FakeResponse(404, {"error": {"message": "not found"}})


def _event() -> dict[str, Any]:
    start = datetime(2026, 11, 22, 9, tzinfo=timezone(timedelta(hours=9)))
    return {"summary": "x", "start": {"dateTime": start.isoformat()}, "end": {"dateTime": (start + timedelta(minutes=15)).isoformat()}}


def test_list_events_follows_pages_and_quotes_id() -> None:
    session = FakeSession()
    now = datetime(2026, 11, 21, tzinfo=timezone.utc)
    events = GoogleCalendar(session).list_events(MAIN_ID, now, now + timedelta(days=14))
    assert len(events) == 2
    # カレンダーの ID の @ は URL の中で符号化する
    assert session.calls[0][1] == "calendars/me%40example.com/events"
    assert session.calls[0][2]["params"]["singleEvents"] == "true"


def test_add_to_list_tolerates_conflict() -> None:
    entry = GoogleCalendar(FakeSession()).add_to_list(MAIN_ID)
    assert entry["accessRole"] == "reader"


def test_write_refused_unless_allowed() -> None:
    session = FakeSession()
    cal = GoogleCalendar(session)
    with pytest.raises(WriteNotAllowed):
        cal.insert_event(MAIN_ID, _event(), "h1")
    with pytest.raises(WriteNotAllowed):
        cal.delete_event(MAIN_ID, "ev1")
    assert session.calls == []  # サーバーには何も送らない


def test_insert_is_idempotent_and_has_no_notifications() -> None:
    session = FakeSession()
    cal = GoogleCalendar(session, writable=frozenset({PROPOSAL_ID}))
    created, made = cal.insert_event(PROPOSAL_ID, _event(), "h1")
    again, made_again = cal.insert_event(PROPOSAL_ID, _event(), "h1")
    assert made and not made_again and again["id"] == created["id"]
    assert created["extendedProperties"]["private"][HIBI_ID_KEY] == "h1"
    posts = [c for c in session.calls if c[0] == "POST"]
    assert len(posts) == 1 and posts[0][2]["params"] == {"sendUpdates": "none"}


def test_insert_refuses_attendees() -> None:
    cal = GoogleCalendar(FakeSession(), writable=frozenset({PROPOSAL_ID}))
    with pytest.raises(WriteNotAllowed):
        cal.insert_event(PROPOSAL_ID, {**_event(), "attendees": [{"email": "a@example.net"}]}, "h2")


def test_delete_only_hibi_events() -> None:
    session = FakeSession()
    cal = GoogleCalendar(session, writable=frozenset({PROPOSAL_ID}))
    created, _ = cal.insert_event(PROPOSAL_ID, _event(), "h1")
    with pytest.raises(WriteNotAllowed):
        cal.delete_event(PROPOSAL_ID, "foreign")
    assert not any(c[0] == "DELETE" for c in session.calls)
    cal.delete_event(PROPOSAL_ID, created["id"])
    assert created["id"] not in session.events


def test_create_proposal_calendar_once() -> None:
    session = FakeSession()
    cal = GoogleCalendar(session)
    first = cal.create_proposal_calendar(MAIN_ID)
    second = cal.create_proposal_calendar(MAIN_ID)
    assert first["id"] == second["id"] == PROPOSAL_ID
    assert PROPOSAL_MARKER in first["description"]
    acl = [c for c in session.calls if c[1].endswith("/acl")]
    assert len(acl) == 1
    assert acl[0][2]["json"] == {"role": "writer", "scope": {"type": "user", "value": MAIN_ID}}


def test_api_error_is_raised() -> None:
    cal = GoogleCalendar(FakeSession())
    with pytest.raises(CalendarError) as info:
        cal._call("GET", "nowhere")
    assert info.value.status == 404


def test_write_log_is_private(tmp_path: Path) -> None:
    path = append_write_log(tmp_path, {"action": "insert_event", "hibi_id": "h1"})
    append_write_log(tmp_path, {"action": "delete_event", "hibi_id": "h1"})
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r["action"] for r in lines] == ["insert_event", "delete_event"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_calendar_config() -> None:
    cfg = parse_config({"calendar": {"read": ["me@example.com"], "share_with": "me@example.com"}})
    assert cfg.calendar is not None and cfg.calendar.read == ("me@example.com",)
    with pytest.raises(ConfigError):
        parse_config({"calendar": {"read": [], "share_with": "me@example.com"}})
    with pytest.raises(ConfigError):
        parse_config({"calendar": {"read": ["me@example.com"], "share_with": "you@example.com"}})
