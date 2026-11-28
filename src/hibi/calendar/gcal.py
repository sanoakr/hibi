"""Google Calendar API（サービスアカウント）の窓口（design.md §5.2・§8・§11）。

- 読むのは、サービスアカウントに共有したカレンダーだけ
- 書くのは `writable` に入れたカレンダー（提案用）だけ。招待者は付けない。通知は送らない（`sendUpdates=none`）
- 予定には `extendedProperties.private.hibi_id` を付け、同じ印の予定を二度作らない。印の無い予定は消さない
"""
from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from hibi.secrets import read_secret

CALENDAR_API = "https://www.googleapis.com/calendar/v3"
# サービスアカウントの権限は、共有の設定で決まる。スコープは提案用のカレンダーを作るのに要る広さにする
SCOPES = ("https://www.googleapis.com/auth/calendar",)
SERVICE_ACCOUNT_SECRET = "google-service-account"
PROPOSAL_SUMMARY = "hibi 提案"
PROPOSAL_MARKER = "hibi:proposal-calendar"
PROPOSAL_TIME_ZONE = "Asia/Tokyo"
# 共有した本人が提案を消したり直したりできる権限
PROPOSAL_SHARE_ROLE = "writer"
HIBI_ID_KEY = "hibi_id"
EVENTS_PAGE_SIZE = 2500
HTTP_CONFLICT = 409
HTTP_NOT_FOUND = 404
HTTP_GONE = 410


class CalendarError(Exception):
    """API の呼び出しが失敗した。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status}: {message}")
        self.status = status


class WriteNotAllowed(CalendarError):
    """書いてはいけない先・内容への書き込みを断った（サーバーには送っていない）。"""

    def __init__(self, message: str) -> None:
        super().__init__(0, message)


class Response(Protocol):
    status_code: int

    def json(self) -> Any: ...


class Session(Protocol):
    def request(self, method: str, url: str, **kwargs: Any) -> Response: ...


def _path(*parts: str) -> str:
    return "/".join(quote(p, safe="") for p in parts)


def session_from_secret(home: Path) -> Session:
    """`~/.hibi/secrets/google-service-account` の鍵で、認証つきの HTTP セッションを作る。"""
    # google-auth はここでだけ読み込む（試験では偽のセッションを使う）
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account

    info = json.loads(read_secret(home, SERVICE_ACCOUNT_SECRET))
    creds = service_account.Credentials.from_service_account_info(info, scopes=list(SCOPES))
    return AuthorizedSession(creds)


class GoogleCalendar:
    """Calendar API の薄い窓口。書き込みの制限はここで強制する。"""

    def __init__(self, session: Session, writable: frozenset[str] = frozenset()) -> None:
        self._session = session
        self._writable = writable

    def allow_write(self, calendar_id: str) -> None:
        """書き込んでよいカレンダーを足す（提案用のカレンダーを見つけた・作ったときだけ使う）。"""
        self._writable = self._writable | {calendar_id}

    # --- 呼び出し
    def _call(self, method: str, path: str, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if params:
            kwargs["params"] = params
        if body is not None:
            kwargs["json"] = body
        resp = self._session.request(method, f"{CALENDAR_API}/{path}", **kwargs)
        if resp.status_code >= 400:
            try:
                message = resp.json().get("error", {}).get("message", "")
            except ValueError:
                message = ""
            raise CalendarError(resp.status_code, message)
        if resp.status_code == 204:
            return {}
        return resp.json()

    def _pages(self, path: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        token: str | None = None
        while True:
            page = self._call("GET", path, {**params, **({"pageToken": token} if token else {})})
            yield from page.get("items", [])
            token = page.get("nextPageToken")
            if not token:
                return

    # --- 読む
    def calendar_list(self) -> list[dict[str, Any]]:
        """サービスアカウントのカレンダーの一覧。"""
        return list(self._pages("users/me/calendarList", {}))

    def add_to_list(self, calendar_id: str) -> dict[str, Any]:
        """共有されたカレンダーを一覧に足す（共有しただけでは一覧に載らない）。すでにあればそれを返す。"""
        try:
            return self._call("POST", "users/me/calendarList", body={"id": calendar_id})
        except CalendarError as exc:
            if exc.status != HTTP_CONFLICT:
                raise
            return self._call("GET", _path("users", "me", "calendarList", calendar_id))

    def list_events(self, calendar_id: str, time_min: datetime, time_max: datetime) -> list[dict[str, Any]]:
        """期間の予定（繰り返しは展開する）。"""
        params = {
            "timeMin": time_min.isoformat(),
            "timeMax": time_max.isoformat(),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": EVENTS_PAGE_SIZE,
        }
        return list(self._pages(_path("calendars", calendar_id, "events"), params))

    def find_proposal_calendar(self) -> dict[str, Any] | None:
        """サービスアカウントが持ち主で、提案用の印があるカレンダー。"""
        for item in self.calendar_list():
            if item.get("accessRole") == "owner" and PROPOSAL_MARKER in (item.get("description") or ""):
                return item
        return None

    # --- 書く
    def create_proposal_calendar(self, share_with: str) -> dict[str, Any]:
        """提案用のカレンダーを作り、本人に共有する。すでにあればそれを返す（二重に作らない）。"""
        existing = self.find_proposal_calendar()
        if existing is not None:
            return existing
        created = self._call(
            "POST",
            "calendars",
            body={
                "summary": PROPOSAL_SUMMARY,
                "description": f"hibi が作る予定の候補（{PROPOSAL_MARKER}）。本カレンダーではない",
                "timeZone": PROPOSAL_TIME_ZONE,
            },
        )
        self._call(
            "POST",
            _path("calendars", created["id"], "acl"),
            params={"sendNotifications": "true"},
            body={"role": PROPOSAL_SHARE_ROLE, "scope": {"type": "user", "value": share_with}},
        )
        return created

    def _check_writable(self, calendar_id: str) -> None:
        if calendar_id not in self._writable:
            raise WriteNotAllowed(f"書き込みが許されていないカレンダーです: {calendar_id}")

    def find_by_hibi_id(self, calendar_id: str, hibi_id: str) -> dict[str, Any] | None:
        items = self._call(
            "GET",
            _path("calendars", calendar_id, "events"),
            {"privateExtendedProperty": f"{HIBI_ID_KEY}={hibi_id}", "showDeleted": "false"},
        ).get("items", [])
        return items[0] if items else None

    def insert_event(self, calendar_id: str, event: dict[str, Any], hibi_id: str) -> tuple[dict[str, Any], bool]:
        """hibi の印を付けて予定を作る。同じ印の予定があれば作らずにそれを返す。戻り値は（予定, 作ったか）。"""
        self._check_writable(calendar_id)
        if event.get("attendees"):
            raise WriteNotAllowed("招待者のある予定は作りません（他人に通知が届くため）")
        existing = self.find_by_hibi_id(calendar_id, hibi_id)
        if existing is not None:
            return existing, False
        body = dict(event)
        props = dict(body.get("extendedProperties") or {})
        private = dict(props.get("private") or {})
        private[HIBI_ID_KEY] = hibi_id
        props["private"] = private
        body["extendedProperties"] = props
        created = self._call("POST", _path("calendars", calendar_id, "events"), params={"sendUpdates": "none"}, body=body)
        return created, True

    def delete_event(self, calendar_id: str, event_id: str) -> None:
        """hibi が作った予定（印のあるもの）だけを消す。"""
        self._check_writable(calendar_id)
        event = self._call("GET", _path("calendars", calendar_id, "events", event_id))
        if not (event.get("extendedProperties") or {}).get("private", {}).get(HIBI_ID_KEY):
            raise WriteNotAllowed("hibi が作っていない予定は消しません")
        try:
            self._call("DELETE", _path("calendars", calendar_id, "events", event_id), params={"sendUpdates": "none"})
        except CalendarError as exc:
            if exc.status not in (HTTP_GONE, HTTP_NOT_FOUND):
                raise


def _patch_event(self: GoogleCalendar, calendar_id: str, event_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    """hibi が作った予定（印のあるもの）だけを変える。招待者は付けられない。通知は出さない。"""
    self._check_writable(calendar_id)
    if "attendees" in fields:
        raise WriteNotAllowed("招待者は付けません（他人に通知が届くため）")
    event = self._call("GET", _path("calendars", calendar_id, "events", event_id))
    if not (event.get("extendedProperties") or {}).get("private", {}).get(HIBI_ID_KEY):
        raise WriteNotAllowed("hibi が作っていない予定は変えません")
    allowed = {k: v for k, v in fields.items() if k in PATCHABLE_FIELDS}
    if not allowed:
        raise WriteNotAllowed("変えられる項目がありません")
    return self._call("PATCH", _path("calendars", calendar_id, "events", event_id), params={"sendUpdates": "none"}, body=allowed)


def _get_event(self: GoogleCalendar, calendar_id: str, event_id: str) -> dict[str, Any]:
    return self._call("GET", _path("calendars", calendar_id, "events", event_id))


def _access_role(self: GoogleCalendar, calendar_id: str) -> str:
    """そのカレンダーに対するサービスアカウントの権限（reader / writer / owner など）。"""
    for item in self.calendar_list():
        if item.get("id") == calendar_id:
            return str(item.get("accessRole") or "")
    return ""


PATCHABLE_FIELDS = ("summary", "description", "location", "start", "end", "transparency")
GoogleCalendar.patch_event = _patch_event  # type: ignore[attr-defined]
GoogleCalendar.get_event = _get_event  # type: ignore[attr-defined]
GoogleCalendar.access_role = _access_role  # type: ignore[attr-defined]


def append_write_log(home: Path, record: dict[str, Any]) -> Path:
    """カレンダーへの書き込みを `calendar-writes.jsonl` に追記する（正本、design.md §4・§8）。"""
    path = home / "calendar-writes.jsonl"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with open(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": uuid.uuid4().hex[:12], "ts": datetime.now().astimezone().isoformat(timespec="seconds"), **record}, ensure_ascii=False) + "\n")
    return path
