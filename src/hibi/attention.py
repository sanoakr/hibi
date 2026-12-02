"""いま知らせる件（design.md §9.1）。

hibi は「いま知らせる件」を決めて返すだけで、自分では送らない（§1「外に勝手に出さない」）。
送るのは同じサーバーの Orca の bot（Mentor）で、送ったら `ack` で記録を残す。記録のある鍵はもう返さない。

- 中身は種類・時刻・題・リンクだけ。メールの本文・差出人のアドレス・座標は入れない
- 静かな時間は何も返さない。予定の件は時間が過ぎれば消え、タスクと点検の件は日付つきの鍵なので明けてから出る
- 場所を使う件（leave_soon・arrived）は、場所の入口（§5.4）と一緒に足す
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from hibi.brief import _parse_when
from hibi.calendar.collect import PROPOSAL_META_KEY
from hibi.config import NotifyConfig
from hibi.health import read_history
from hibi.store import Store
from hibi.tasks.log import TaskLog
from hibi.tasks.model import Task, urgency

NOTIFY_LOG_FILE_NAME = "notify-log.jsonl"
URGENT = "urgent"
NORMAL = "normal"
NEW_TASK_HOURS = 24  # 作られてからこの時間内の急ぎのタスクは「新しい急ぎ」とする
MAX_ACK_KEYS = 50
KEY_MAX_CHARS = 300
REF_MAX_CHARS = 300
CHANNEL_MAX_CHARS = 40
KEY_RE = re.compile(r"^[a-z_]+:[^\s]+$")
KIND_LABELS = {
    "event_soon": "まもなく予定",
    "task_now": "急ぎのタスク",
    "new_urgent": "新しい急ぎのタスク",
    "health": "点検",
}


@dataclass(frozen=True)
class Item:
    """知らせる件 1 つ。`key` は変わらない鍵で、送った記録はこれで引く。"""

    key: str
    kind: str
    level: str
    title: str
    when: str | None = None
    task_id: str | None = None

    def to_dict(self, detail: str) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key, "kind": self.kind, "label": KIND_LABELS.get(self.kind, self.kind),
                               "level": self.level, "when": self.when}
        if detail == "title":
            out["title"] = self.title
        if self.task_id:
            out["task_id"] = self.task_id
        return out


def in_quiet(now: datetime, quiet: tuple[tuple[int, int], tuple[int, int]] | None) -> bool:
    """静かな時間の中か。始めが終わりより遅ければ日をまたぐ（22:00-06:30 など）。"""
    if quiet is None:
        return False
    start, end = time(*quiet[0]), time(*quiet[1])
    t = now.timetz().replace(tzinfo=None)
    if start < end:
        return start <= t < end
    return t >= start or t < end


def events_soon(store: Store, now: datetime, lead_minutes: int) -> list[Item]:
    """開始が lead_minutes 分以内の予定（終日・「空き」・提案用・取り消しを除く）。"""
    tz = now.tzinfo
    proposal = store.get_meta(PROPOSAL_META_KEY) or ""
    rows = store.conn.execute(
        "SELECT calendar_id, event_id, summary, start FROM calendar_events WHERE all_day = 0 "
        "AND COALESCE(transparency, '') != 'transparent' AND COALESCE(status, '') != 'cancelled' AND calendar_id != ? "
        "AND start < ? AND end > ?",
        (proposal, (now + timedelta(days=1)).isoformat(), (now - timedelta(days=1)).isoformat()),
    ).fetchall()
    limit = now + timedelta(minutes=lead_minutes)
    items = []
    for r in rows:
        start, _ = _parse_when(r["start"], tz)
        if now < start <= limit:
            items.append(Item(key=f"event_soon:{r['calendar_id']}:{r['event_id']}:{start.isoformat()}", kind="event_soon",
                              level=URGENT, title=r["summary"] or "（無題の予定）", when=start.isoformat()))
    return items


def urgent_tasks(tasks: dict[str, Task], now: datetime) -> list[Item]:
    """期限切れか「今すぐ」のタスク（1 日 1 回）。作られて間もないものは「新しい急ぎ」とする。"""
    items = []
    for t in tasks.values():
        if not t.is_open or t.snoozed(now) or urgency(t, now) not in ("overdue", "now"):
            continue
        created = datetime.fromisoformat(t.created_at) if t.created_at else None
        fresh = created is not None and now - created <= timedelta(hours=NEW_TASK_HOURS)
        due = t.due_at(now.tzinfo)
        items.append(Item(key=f"task_now:{t.id}:{now.date().isoformat()}", kind="new_urgent" if fresh else "task_now",
                          level=URGENT, title=t.title, when=due.isoformat() if due else None, task_id=t.id))
    return items


def health_alerts(home: Path, now: datetime) -> list[Item]:
    """今日の点検の失敗・警告（点検の名前だけを出す）。"""
    today = [r for r in read_history(home) if datetime.fromisoformat(r["ts"]).date() == now.date()]
    if not today:
        return []
    latest = today[-1]
    items = []
    for check in latest.get("checks", []):
        name = str(check.get("name", "?"))
        if not check.get("ok", True):
            items.append(Item(key=f"health:{now.date().isoformat()}:{name}", kind="health", level=URGENT, title=f"点検の失敗: {name}", when=latest["ts"]))
        elif check.get("warning"):
            items.append(Item(key=f"health:{now.date().isoformat()}:{name}:warn", kind="health", level=URGENT, title=f"点検の警告: {name}", when=latest["ts"]))
    return items


def sent_log(home: Path) -> list[dict[str, Any]]:
    path = home / NOTIFY_LOG_FILE_NAME
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def sent_keys(home: Path) -> set[str]:
    return {k for rec in sent_log(home) for k in rec.get("keys", [])}


def pending(home: Path, now: datetime, notify: NotifyConfig) -> list[Item]:
    """いま知らせる件（まだ送っていないもの）。急ぎ → 時刻の順。"""
    if in_quiet(now, notify.quiet):
        return []
    store = Store.open(home)
    try:
        items = events_soon(store, now, notify.event_lead_minutes)
    finally:
        store.close()
    items += urgent_tasks(TaskLog(home).tasks(), now)
    items += health_alerts(home, now)
    done = sent_keys(home)
    fresh = [i for i in items if i.key not in done]
    return sorted(fresh, key=lambda i: (i.level != URGENT, i.when or "~", i.key))


def ack(home: Path, now: datetime, keys: list[str], ref: str | None = None, channel: str = "slack") -> dict[str, Any]:
    """送った記録を `notify-log.jsonl` に追記する。記録のある鍵は `pending` が返さなくなる。"""
    if not keys or len(keys) > MAX_ACK_KEYS:
        raise ValueError(f"keys は 1〜{MAX_ACK_KEYS} 件")
    for key in keys:
        if not isinstance(key, str) or len(key) > KEY_MAX_CHARS or not KEY_RE.match(key):
            raise ValueError(f"鍵の形が違います: {str(key)[:60]!r}（hibi_attention が返した key をそのまま渡す）")
    if ref is not None and (not isinstance(ref, str) or len(ref) > REF_MAX_CHARS or not ref.strip()):
        raise ValueError(f"ref は {REF_MAX_CHARS} 字までの文字列")
    if not channel or len(channel) > CHANNEL_MAX_CHARS:
        raise ValueError(f"channel は {CHANNEL_MAX_CHARS} 字まで")
    record = {"ts": now.isoformat(timespec="seconds"), "keys": list(dict.fromkeys(keys)), "channel": channel, "ref": ref}
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(home / NOTIFY_LOG_FILE_NAME, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with open(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"recorded": len(record["keys"])}


def lookup(home: Path, ref: str) -> dict[str, Any]:
    """投稿の ref から、送った鍵とタスクの id を引く（✅ の反応でタスクを済みにするため）。"""
    if not ref or not ref.strip():
        raise ValueError("ref が空です")
    keys = [k for rec in sent_log(home) if rec.get("ref") == ref for k in rec.get("keys", [])]
    task_ids = []
    for key in keys:
        parts = key.split(":")
        if parts[0] == "task_now" and len(parts) >= 3:
            task_ids.append(parts[1])
    return {"ref": ref, "keys": list(dict.fromkeys(keys)), "task_ids": list(dict.fromkeys(task_ids))}
