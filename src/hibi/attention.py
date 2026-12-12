"""いま知らせる件（design.md §9.1）。

hibi は「いま知らせる件」を決めて返すだけで、自分では送らない（§1「外に勝手に出さない」）。
送るのは同じサーバーの Orca の bot（Mentor）で、送ったら `ack` で記録を残す。記録のある鍵はもう返さない。

- 中身は種類・時刻・題・リンクだけ。メールの本文・差出人のアドレス・座標は入れない
- 静かな時間は何も返さない。予定の件は時間が過ぎれば消え、タスクと点検の件は日付つきの鍵なので明けてから出る
- 場所を使う件（leave_soon・arrived）は、いまの場所（places.py、§5.4）と予定の場所の欄から決める。場所は名前（label）だけを出す
- 提案（focus_slot・waiting_stale・meeting_prep、2026-12-13）は定時の要約以外に Mentor が出す助言。
  `[notify] suggest_hours` の中だけで、1 日 `suggest_per_day` 件まで（送った記録で数える）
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
from hibi.planner import read_busy
from hibi.store import Store
from hibi.tasks.log import TaskLog
from hibi.tasks.model import Task, sort_key, urgency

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
# 提案（定時の要約以外の助言）
FOCUS_MIN_MINUTES = 30  # これより短い空きでは勧めない
FOCUS_START_WINDOW_MINUTES = 15  # 空きが始まってからこの分のあいだだけ勧める（5 分ごとの見張りで 1 回拾う）
WAITING_STALE_DAYS = 3  # 「待ち」のまま、これだけ動きが無ければ知らせる
PREP_LEAD_MINUTES = 60  # 予定のこの分前から、関係しそうなタスクを添えて知らせる（event_soon より前）
PREP_MIN_COMMON = 4  # 予定とタスクの題に、これだけの長さの共通の文字列があれば「関係しそう」とする
SUGGEST_KEY_PREFIXES = ("focus:", "waiting_stale:", "prep:")
KIND_LABELS = {
    "leave_soon": "そろそろ出る",
    "arrived": "着いた",
    "event_soon": "まもなく予定",
    "task_now": "急ぎのタスク",
    "new_urgent": "新しい急ぎのタスク",
    "health": "点検",
    "focus_slot": "空き時間の提案",
    "waiting_stale": "動かない待ち",
    "meeting_prep": "予定の前に",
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
    """静かな時間の中か。始めが終わりより遅ければ日をまたぐ（22:00-07:00 など）。"""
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


def in_hours(now: datetime, hours: tuple[tuple[int, int], tuple[int, int]]) -> bool:
    """提案を出す時間帯の中か（日をまたがない）。"""
    t = now.timetz().replace(tzinfo=None)
    return time(*hours[0]) <= t < time(*hours[1])


def _suggestable(t: Task, now: datetime) -> bool:
    """勧めてよいタスク（開いていて、先送り・待ちでなく、長期の親でない）。"""
    return t.is_open and t.status != "waiting" and not t.snoozed(now) and t.kind != "long"


def focus_slot(store: Store, tasks: dict[str, Task], now: datetime, hours: tuple[tuple[int, int], tuple[int, int]]) -> list[Item]:
    """空き時間の始まりに、いちばん急ぐタスクを 1 つ勧める（空きが 30 分以上あるとき）。

    急ぐものが無ければ、期限なし・先のタスクも勧める（手の空いた時間を使うため。数は 1 日の上限で抑える）。
    """
    tz = now.tzinfo
    day_start = datetime.combine(now.date(), time(*hours[0]), tzinfo=tz)
    day_end = datetime.combine(now.date(), time(*hours[1]), tzinfo=tz)
    busy = read_busy(store, store.get_meta(PROPOSAL_META_KEY), now)
    if any(s <= now < e for s, e in busy):
        return []
    gap_start = max([e for _, e in busy if e <= now] + [day_start])
    gap_end = min([s for s, _ in busy if s > now] + [day_end])
    if now - gap_start > timedelta(minutes=FOCUS_START_WINDOW_MINUTES) or gap_end - now < timedelta(minutes=FOCUS_MIN_MINUTES):
        return []
    candidates = sorted((t for t in tasks.values() if _suggestable(t, now)), key=lambda t: sort_key(t, now))
    if not candidates:
        return []
    t = candidates[0]
    minutes = int((gap_end - now).total_seconds() // 60)
    note = f"{gap_start:%H:%M}–{gap_end:%H:%M} が空いています（あと {minutes} 分）"
    due = t.due_at(tz)
    return [Item(key=f"focus:{now.date().isoformat()}:{gap_start:%H%M}", kind="focus_slot", level=NORMAL, title=t.title,
                 when=due.isoformat() if due else None, task_id=t.id, note=note)]


def _last_moved(t: Task) -> datetime | None:
    stamps = [datetime.fromisoformat(v) for v in (t.updated_at, t.last_activity, t.created_at) if v]
    return max(stamps) if stamps else None


def waiting_stale(tasks: dict[str, Task], now: datetime) -> list[Item]:
    """「待ち」のまま 3 日以上動きの無いタスク（動くまで 1 回だけ）。"""
    items = []
    for t in tasks.values():
        if not t.is_open or t.status != "waiting" or t.snoozed(now):
            continue
        moved = _last_moved(t)
        if moved is None or now - moved < timedelta(days=WAITING_STALE_DAYS):
            continue
        days = (now - moved).days
        items.append(Item(key=f"waiting_stale:{t.id}:{moved.date().isoformat()}", kind="waiting_stale", level=NORMAL,
                          title=t.title, when=moved.isoformat(), task_id=t.id, note=f"待ちのまま {days} 日動いていません"))
    return items


def common_length(a: str, b: str) -> int:
    """2 つの文字列に共通する、いちばん長い連続した部分の長さ。"""
    best = 0
    prev = [0] * (len(b) + 1)
    for ca in a:
        cur = [0] * (len(b) + 1)
        for j, cb in enumerate(b, 1):
            if ca == cb:
                cur[j] = prev[j - 1] + 1
                best = max(best, cur[j])
        prev = cur
    return best


def meeting_prep(store: Store, tasks: dict[str, Task], now: datetime, lead_minutes: int) -> list[Item]:
    """1 時間以内に始まる予定に、題が重なる開いたタスクがあれば知らせる（10 分前の知らせより前に）。"""
    items = []
    open_tasks = sorted((t for t in tasks.values() if _suggestable(t, now)), key=lambda t: sort_key(t, now))
    for r, start in _upcoming(store, now, now + timedelta(minutes=PREP_LEAD_MINUTES)):
        if start - now <= timedelta(minutes=lead_minutes):
            continue  # まもなく予定（event_soon）に任せる
        summary = r["summary"] or ""
        related = [t for t in open_tasks if common_length(summary, t.title) >= PREP_MIN_COMMON]
        if not related:
            continue
        t = related[0]
        more = f" ほか {len(related) - 1} 件" if len(related) > 1 else ""
        items.append(Item(key=f"prep:{r['calendar_id']}:{r['event_id']}:{start.isoformat()}", kind="meeting_prep", level=NORMAL,
                          title=summary or "（無題の予定）", when=start.isoformat(), task_id=t.id,
                          note=f"{start:%H:%M} 開始。関係しそうなタスク：{t.title}{more}"))
    return items


def suggestions_sent_today(home: Path, now: datetime) -> int:
    """今日送った提案の件数（1 日の上限に使う）。"""
    today = now.date()
    return sum(1 for rec in sent_log(home) if _rec_date(rec) == today
               for k in rec.get("keys", []) if k.startswith(SUGGEST_KEY_PREFIXES))


def _rec_date(rec: dict[str, Any]) -> Any:
    try:
        return datetime.fromisoformat(rec["ts"]).date()
    except (KeyError, TypeError, ValueError):
        return None


def suggestions(home: Path, now: datetime, notify: NotifyConfig, tasks: dict[str, Task], done: set[str]) -> list[Item]:
    """提案（空き時間・動かない待ち・予定の前）。時間帯の外と、1 日の上限に達したあとは出さない。"""
    if notify.suggest_per_day <= 0 or not in_hours(now, notify.suggest_hours):
        return []
    left = notify.suggest_per_day - suggestions_sent_today(home, now)
    if left <= 0:
        return []
    store = Store.open(home)
    try:
        # 予定の前 → 空き時間 → 待ち の順（時刻に縛られるものを先に）
        items = meeting_prep(store, tasks, now, notify.event_lead_minutes) + focus_slot(store, tasks, now, notify.suggest_hours)
    finally:
        store.close()
    items += waiting_stale(tasks, now)
    return [i for i in items if i.key not in done][:left]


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
    tasks = TaskLog(home).tasks()
    items += urgent_tasks(tasks, now)
    items += health_alerts(home, now)
    items += _place_items(home, now)
    done = sent_keys(home)
    # 出る時刻を知らせた予定は、10 分前の知らせを出さない（同じ予定で二度鳴らさない）
    fresh = [i for i in items if i.key not in done and not (i.kind == "event_soon" and leave_key(i.key) in done)]
    urgent_first = sorted(fresh, key=lambda i: (i.level != URGENT, i.when or "~", i.key))
    return urgent_first + suggestions(home, now, notify, tasks, done)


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
