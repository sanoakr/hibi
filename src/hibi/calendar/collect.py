"""カレンダーの写しの取り込み（design.md §5.2）。

共有されたカレンダーと提案用のカレンダーについて、前後の期間（7 日前〜60 日後）の予定を取り、写しを入れ替える。
P1 では syncToken の差分を使わない（期間が短く、15 分ごとに取り直しても API の上限に遠く届かないため）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from hibi.calendar.gcal import HIBI_ID_KEY, GoogleCalendar
from hibi.config import AppConfig
from hibi.store import Store, now_iso

PAST_DAYS = 7
FUTURE_DAYS = 60
LOCATION_MAX_CHARS = 200  # 予定の場所の欄（部屋番号やキャンパス名）。長い住所などは切る
PROPOSAL_KEY = "proposal"
PROPOSAL_META_KEY = "proposal_calendar_id"


def normalize_event(event: dict[str, Any]) -> dict[str, object] | None:
    """API の予定を写しの行にする。取り消された予定は None。"""
    if event.get("status") == "cancelled":
        return None
    start = event.get("start") or {}
    end = event.get("end") or {}
    all_day = "date" in start
    start_value = start.get("date") or start.get("dateTime")
    end_value = end.get("date") or end.get("dateTime") or start_value
    if not start_value:
        return None
    return {
        "event_id": event["id"],
        "status": event.get("status"),
        "summary": event.get("summary") or "",
        "start": start_value,
        "end": end_value,
        "all_day": int(all_day),
        "transparency": event.get("transparency"),
        "location": (event.get("location") or "")[:LOCATION_MAX_CHARS] or None,
        "ical_uid": event.get("iCalUID"),
        "hibi_id": ((event.get("extendedProperties") or {}).get("private") or {}).get(HIBI_ID_KEY),
        "updated": event.get("updated"),
        "fetched_at": now_iso(),
    }


@dataclass
class CalendarCollectResult:
    counts: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def collect_calendars(config: AppConfig, cal: GoogleCalendar, store: Store, now: datetime | None = None) -> CalendarCollectResult:
    result = CalendarCollectResult()
    if config.calendar is None:
        return result
    now = now or datetime.now().astimezone()
    start, end = now - timedelta(days=PAST_DAYS), now + timedelta(days=FUTURE_DAYS)
    targets = list(config.calendar.read)
    try:
        proposal = cal.find_proposal_calendar()
        if proposal is not None:
            targets.append(proposal["id"])
            store.set_meta(PROPOSAL_META_KEY, proposal["id"])
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"{PROPOSAL_KEY}: {type(exc).__name__}: {exc}")
    for calendar_id in targets:
        try:
            events = cal.list_events(calendar_id, start, end)
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"{calendar_id.split('@')[0][:12]}: {type(exc).__name__}: {exc}")
            continue
        rows = [r for r in (normalize_event(e) for e in events) if r is not None]
        result.counts[calendar_id] = store.replace_calendar_window(calendar_id, start.isoformat(), end.isoformat(), rows)
    store.conn.commit()
    return result
