"""Teams の接続確認（P4-0）。件数だけを出す（チャットの名前・人の名前・本文は出さない）。"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from hibi.teams.graph import Graph, GraphError

CHAT_LIMIT = 200
RECENT_DAYS = 7
SAMPLE_CHATS = 20
MESSAGES_PER_CHAT = 50


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def probe(graph: Graph, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    me = graph.get("/me?$select=id")
    my_id = me.get("id")
    chats = list(graph.pages("/me/chats?$expand=lastMessagePreview&$top=50", limit=CHAT_LIMIT))
    since = now - timedelta(days=RECENT_DAYS)
    recent = [c for c in chats if (_ts((c.get("lastMessagePreview") or {}).get("createdDateTime")) or datetime.min.replace(tzinfo=timezone.utc)) >= since]
    report: dict[str, Any] = {
        "me": bool(my_id),
        "chats": len(chats),
        "chat_types": dict(Counter(c.get("chatType", "?") for c in chats)),
        f"chats_active_{RECENT_DAYS}d": len(recent),
    }
    stats: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    for chat in sorted(recent, key=lambda c: (c.get("lastMessagePreview") or {}).get("createdDateTime") or "", reverse=True)[:SAMPLE_CHATS]:
        try:
            msgs = graph.get(f"/chats/{chat['id']}/messages?$top={MESSAGES_PER_CHAT}").get("value", [])
        except GraphError as exc:
            errors[str(exc.status)] += 1
            continue
        for m in msgs:
            created = _ts(m.get("createdDateTime"))
            if created is None or created < since or m.get("messageType") != "message":
                continue
            stats["messages"] += 1
            sender = ((m.get("from") or {}).get("user") or {}).get("id")
            if sender == my_id:
                stats["from_me"] += 1
            if any(((x.get("mentioned") or {}).get("user") or {}).get("id") == my_id for x in m.get("mentions") or []):
                stats["mentions_me"] += 1
            stats[f"in_{chat.get('chatType', '?')}"] += 1
    report[f"sampled_chats"] = min(len(recent), SAMPLE_CHATS)
    report[f"messages_{RECENT_DAYS}d"] = dict(stats)
    if errors:
        report["message_errors"] = dict(errors)
    return report
