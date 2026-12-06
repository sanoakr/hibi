"""いま知らせる件（design.md §9.1）。

hibi は「いま知らせる件」を決めて返すだけで、自分では送らない（§1「外に勝手に出さない」）。
送るのは同じサーバーの Orca の bot（Mentor）で、送ったら `ack` で記録を残す。記録のある鍵はもう返さない。

- 中身は種類・時刻・題・リンクだけ。メールの本文・差出人のアドレス・座標は入れない
- 静かな時間は何も返さない。予定の件は時間が過ぎれば消え、タスクと点検の件は日付つきの鍵なので明けてから出る
- 場所を使う件（leave_soon・arrived）は、いまの場所（places.py、§5.4）と予定の場所の欄から決める。場所は名前（label）だけを出す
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
from hibi.places import PlacesConfig, PlacesError, arrivals_since, current, load_places, match_place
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
# 投稿の末尾に書くタスクの印。✅ の反応のとき、投稿の本文からタスクを引く（Slack の ref は投稿の前後で形が変わるため）
TASK_MARK_RE = re.compile(r"\[id:([A-Za-z0-9_-]{1,80})\]")
TEXT_MAX_CHARS = 4000
DEPART_BUFFER_MINUTES = 10  # 出る時刻 = 開始 − 移動時間 − この余裕
LEAVE_LEAD_MINUTES = 15  # 出る時刻のこの分前に知らせる
LEAVE_HORIZON_HOURS = 12  # 出る時刻を計算する予定の範囲（いまから）
ARRIVED_WINDOW_MINUTES = 30  # 着いてからこの分のあいだだけ「着いた」を出す（静かな時間に着いた分は捨てる）
KIND_LABELS = {
    "leave_soon": "そろそろ出る",
    "arrived": "着いた",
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
    note: str | None = None  # 題を含まない補足（出る時刻・場所の名前など）。detail = "count" でも出す
    events: tuple[str, ...] = ()  # 「着いた」に添える、その場所での今日の残りの予定（"10:45 4年セミナー"）

    def to_dict(self, detail: str) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key, "kind": self.kind, "label": KIND_LABELS.get(self.kind, self.kind),
                               "level": self.level, "when": self.when}
        if detail == "title":
            out["title"] = self.title
            if self.events:
                out["events"] = list(self.events)
        elif self.events:
            out["event_count"] = len(self.events)
        if self.note:
            out["note"] = self.note
        if self.task_id:
            out["task_id"] = self.task_id
            out["mark"] = task_mark(self.task_id)
        return out


def task_mark(task_id: str) -> str:
    """投稿の末尾に付けるタスクの印（`[id:t-20261206-ab12cd34]`）。"""
    return f"[id:{task_id}]"


def in_quiet(now: datetime, quiet: tuple[tuple[int, int], tuple[int, int]] | None) -> bool:
    """静かな時間の中か。始めが終わりより遅ければ日をまたぐ（22:00-06:30 など）。"""
    if quiet is None:
        return False
    start, end = time(*quiet[0]), time(*quiet[1])
    t = now.timetz().replace(tzinfo=None)
    if start < end:
        return start <= t < end
    return t >= start or t < end


def _upcoming(store: Store, now: datetime, until: datetime) -> list[Any]:
    """いまから until までに始まる予定（終日・「空き」・提案用・取り消しを除く）。"""
    proposal = store.get_meta(PROPOSAL_META_KEY) or ""
    rows = store.conn.execute(
        "SELECT calendar_id, event_id, summary, start, location FROM calendar_events WHERE all_day = 0 "
        "AND COALESCE(transparency, '') != 'transparent' AND COALESCE(status, '') != 'cancelled' AND calendar_id != ? "
        "AND start < ? AND end > ?",
        (proposal, (until + timedelta(days=1)).isoformat(), (now - timedelta(days=1)).isoformat()),
    ).fetchall()
    out = []
    for r in rows:
        start, _ = _parse_when(r["start"], now.tzinfo)
        if now < start <= until:
            out.append((r, start))
    return sorted(out, key=lambda x: x[1])


def leave_soon(store: Store, places: PlacesConfig, now: datetime) -> list[Item]:
    """予定の場所がいまの場所と違い、出る時刻（開始 − 移動時間 − 10 分）の 15 分前を過ぎた予定（開始までは出す）。"""
    here = current(store, places, now)
    if here["status"] != "at":
        return []
    items = []
    for r, start in _upcoming(store, now, now + timedelta(hours=LEAVE_HORIZON_HOURS)):
        dest = match_place(places, r["location"], r["summary"])
        if dest is None or dest.name == here["place"]:
            continue
        minutes = places.travel_minutes(here["place"], dest.name)
        if minutes is None:
            continue
        depart = start - timedelta(minutes=minutes + DEPART_BUFFER_MINUTES)
        if now < depart - timedelta(minutes=LEAVE_LEAD_MINUTES):
            continue
        late = "（過ぎています）" if now >= depart else ""
        note = f"{depart:%H:%M} に出る{late}。{here['label']}→{dest.label} {minutes} 分、{start:%H:%M} 開始"
        items.append(Item(key=f"leave:{r['calendar_id']}:{r['event_id']}:{start.isoformat()}", kind="leave_soon", level=URGENT,
                          title=r["summary"] or "（無題の予定）", when=start.isoformat(), note=note))
    return items


def arrived(store: Store, places: PlacesConfig, now: datetime) -> list[Item]:
    """着いた場所と、そこでの今日の残りの予定（着いてから 30 分のあいだ）。"""
    items = []
    end_of_day = datetime.combine(now.date(), time(23, 59), tzinfo=now.tzinfo)
    for a in arrivals_since(store, now - timedelta(minutes=ARRIVED_WINDOW_MINUTES), now):
        place = places.get(a["place"])
        if place is None:
            continue
        rest = tuple(f"{start:%H:%M} {r['summary'] or '（無題の予定）'}" for r, start in _upcoming(store, now, end_of_day)
                     if (m := match_place(places, r["location"], r["summary"])) is not None and m.name == place.name)
        note = f"{place.label}に着いた。ここでの今日の残りの予定 {len(rest)} 件"
        items.append(Item(key=f"arrived:{place.name}:{a['at']}", kind="arrived", level=NORMAL, title=place.label,
                          when=a["at"], note=note, events=rest))
    return items


def events_soon(store: Store, now: datetime, lead_minutes: int) -> list[Item]:
    """開始が lead_minutes 分以内の予定（終日・「空き」・提案用・取り消しを除く）。"""
    return [Item(key=f"event_soon:{r['calendar_id']}:{r['event_id']}:{start.isoformat()}", kind="event_soon", level=URGENT,
                 title=r["summary"] or "（無題の予定）", when=start.isoformat())
            for r, start in _upcoming(store, now, now + timedelta(minutes=lead_minutes))]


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
    items += _place_items(home, now)
    done = sent_keys(home)
    # 出る時刻を知らせた予定は、10 分前の知らせを出さない（同じ予定で二度鳴らさない）
    fresh = [i for i in items if i.key not in done and not (i.kind == "event_soon" and leave_key(i.key) in done)]
    return sorted(fresh, key=lambda i: (i.level != URGENT, i.when or "~", i.key))


def leave_key(event_soon_key: str) -> str:
    """event_soon の鍵に対応する leave_soon の鍵（同じ予定・同じ開始）。"""
    return "leave:" + event_soon_key.split(":", 1)[1]


def _place_items(home: Path, now: datetime) -> list[Item]:
    """場所を使う件。places.toml が無ければ出さない。壊れていても他の知らせは止めない（点検で見つける）。"""
    try:
        places = load_places(home)
    except PlacesError:
        return []
    if not places.places:
        return []
    store = Store.open(home)
    try:
        return leave_soon(store, places, now) + arrived(store, places, now)
    finally:
        store.close()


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


def lookup(home: Path, ref: str | None = None, text: str | None = None) -> dict[str, Any]:
    """投稿からタスクを引く（✅ の反応でタスクを済みにするため）。

    `text`（投稿の本文）にある印 `[id:<タスクの id>]` を先に見て、無ければ `ref` で送った記録を引く。
    返すタスクは実在するものだけで、題と済んでいないかを添える。
    """
    has_ref = bool(ref and ref.strip())
    has_text = bool(text and text.strip())
    if not has_ref and not has_text:
        raise ValueError("ref か text のどちらかが要ります")
    if text is not None and len(text) > TEXT_MAX_CHARS:
        raise ValueError(f"text は {TEXT_MAX_CHARS} 字まで")
    keys = [k for rec in sent_log(home) if has_ref and rec.get("ref") == ref for k in rec.get("keys", [])]
    candidates = TASK_MARK_RE.findall(text or "")
    for key in keys:
        parts = key.split(":")
        if parts[0] == "task_now" and len(parts) >= 3:
            candidates.append(parts[1])
    tasks = TaskLog(home).tasks()
    found = [tasks[tid] for tid in dict.fromkeys(candidates) if tid in tasks]
    return {"ref": ref, "keys": list(dict.fromkeys(keys)), "task_ids": [t.id for t in found],
            "tasks": [{"id": t.id, "title": t.title, "open": t.is_open} for t in found]}
