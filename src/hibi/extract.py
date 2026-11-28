"""本番の抽出（design.md §7.2）。ローカルの qwen3.8:27b とプロンプト v1 で、メールから本人のタスクを作る（2026-11-22 の決定）。

- 対象：受信箱の、本文のあるメール（やり取りのある相手・自分宛て・CC・組織の通知）。最初は直近 7 日だけ
- 同じメール（Message-ID で 1 通）は、同じプロンプトの版で二度抽出しない（`extractions` にキャッシュ）
- 本人の作業（assignee が me、kind が reply / todo / deadline / meeting）で、引用が本文に逐語であるものだけをタスクにする
- 返信済みのメールからは reply のタスクを作らない。同じスレッド・同じ種類の開いたタスクがあれば、新しく作らない
- Ollama に届かなければ何もしない（次の回に回す。印を付けないので取りこぼさない）
"""
from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from hibi.eval.prompts import ACTION_KINDS, EXTRACT_SYSTEM, EXTRACT_VERSION, extract_user
from hibi.eval.run import quote_found
from hibi.llm import OLLAMA_URL, CallError, ChatClient, OllamaClient, call, parse_json
from hibi.store import Store, now_iso
from hibi.tasks.log import TaskLog
from hibi.tasks.model import IMPORTANCE

EXTRACT_CATEGORIES = ("correspondent", "direct", "cc", "notice")
INITIAL_DAYS = 7
MAX_PER_RUN = 60
ACTOR = f"llm:{EXTRACT_VERSION}"
_DUE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?$")
_POSITION_TO = "To"
OLLAMA_PING_TIMEOUT_S = 5


@dataclass
class ExtractResult:
    messages: int = 0
    tasks_created: int = 0
    skipped_items: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    unavailable: bool = False


def message_key(row: Any) -> str:
    basis = row["message_id"] or f"{row['from_addr']}|{row['subject']}|{(row['body_text'] or '')[:2000]}"
    return hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:32]


def ollama_available(url: str = OLLAMA_URL) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/api/tags", timeout=OLLAMA_PING_TIMEOUT_S):
            return True
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _position(row: Any, self_addresses: frozenset[str]) -> str:
    if set((row["to_addrs"] or "").split(",")) & self_addresses:
        return _POSITION_TO
    if set((row["cc_addrs"] or "").split(",")) & self_addresses:
        return "CC"
    return "宛先に無い（Bcc・メーリングリスト・別名）"


def _context(store: Store, row: Any) -> list[dict[str, str]]:
    if not row["thread_key"]:
        return []
    prev = store.conn.execute(
        "SELECT from_name, from_addr, received_at, body_text FROM messages WHERE thread_key = ? AND received_at < ? "
        "AND body_text IS NOT NULL AND id != ? ORDER BY received_at DESC LIMIT 2",
        (row["thread_key"], row["received_at"], row["id"]),
    ).fetchall()
    return [{"from": p["from_name"] or p["from_addr"], "date": p["received_at"][:16], "body": p["body_text"]} for p in reversed(prev)]


def as_item(store: Store, row: Any, self_addresses: frozenset[str]) -> dict[str, Any]:
    """抽出の入力（評価と同じ形）。"""
    return {
        "category": row["category"],
        "position": _position(row, self_addresses),
        "received_at": row["received_at"],
        "from_name": row["from_name"] or "",
        "from_addr": row["from_addr"] or "",
        "to": row["to_addrs"] or "",
        "cc": row["cc_addrs"] or "",
        "subject": row["subject"] or "",
        "body": row["body_text"] or "",
        "context": _context(store, row),
    }


def candidates(store: Store, version: str, since: datetime, limit: int) -> list[Any]:
    """まだ抽出していないメール（Message-ID で 1 通、新しいものから）。"""
    done = {r["message_key"] for r in store.conn.execute("SELECT message_key FROM extractions WHERE version = ?", (version,))}
    rows = store.conn.execute(
        f"SELECT * FROM messages WHERE folder_kind = 'inbox' AND body_text IS NOT NULL AND received_at >= ? "
        f"AND category IN ({', '.join('?' for _ in EXTRACT_CATEGORIES)}) ORDER BY received_at DESC",
        (since.isoformat(), *EXTRACT_CATEGORIES),
    )
    picked, seen = [], set()
    for row in rows:
        key = message_key(row)
        if key in done or key in seen:
            continue
        seen.add(key)
        picked.append(row)
        if len(picked) >= limit:
            break
    return picked


def task_id_for(key: str, kind: str, index: int) -> str:
    return "m-" + hashlib.sha1(f"{key}|{kind}|{index}".encode()).hexdigest()[:12]


def keep_items(items: list[dict[str, Any]], item: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """タスクにする項目を選ぶ。捨てた理由を数える。"""
    kept: list[dict[str, Any]] = []
    skipped: dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for it in items:
        if not isinstance(it, dict):
            skip("形が違う")
        elif it.get("kind") not in ACTION_KINDS:
            skip("本人の作業でない種類")
        elif it.get("assignee") != "me":
            skip("本人がやるのでない")
        elif not quote_found(str(it.get("quote") or ""), item):
            skip("引用が本文に無い")
        else:
            kept.append(it)
    return kept, skipped


class Extractor:
    def __init__(self, store: Store, log: TaskLog, self_addresses: frozenset[str], client: ChatClient | None = None,
                 now: datetime | None = None, available: bool | None = None) -> None:
        self.store, self.log, self.self_addresses = store, log, self_addresses
        self.client = client or OllamaClient()
        self.now = now or datetime.now().astimezone()
        self._available = available

    def run(self, limit: int = MAX_PER_RUN) -> ExtractResult:
        result = ExtractResult()
        if not (self._available if self._available is not None else ollama_available()):
            result.unavailable = True
            return result
        rows = candidates(self.store, EXTRACT_VERSION, self.now - timedelta(days=INITIAL_DAYS), limit)
        replied = self.store.replied_message_ids()
        tasks = self.log.tasks()
        open_by_thread = {
            (t.source.get("thread_key"), t.source.get("kind")) for t in tasks.values() if t.is_open and t.source.get("type") == "mail"
        }
        for row in rows:
            key = message_key(row)
            item = as_item(self.store, row, self.self_addresses)
            record: dict[str, Any] = {"message_key": key, "version": EXTRACT_VERSION, "message_id": row["message_id"], "created_at": now_iso()}
            try:
                reply = call(self.client, EXTRACT_SYSTEM, extract_user(item, sorted(self.self_addresses)))
                record["seconds"] = round(reply.seconds, 2)
                parsed = parse_json(reply.content)
                items = parsed.get("items", []) if isinstance(parsed, dict) else []
            except (CallError, ValueError) as exc:
                record["error"] = f"{type(exc).__name__}: {exc}"
                result.errors.append(record["error"])
                # 呼び出しの失敗は記録しない（次の回に取り直す）。JSON の失敗は記録して取り直さない
                if isinstance(exc, ValueError):
                    self._save(record)
                continue
            kept, skipped = keep_items(items, item)
            for reason, n in skipped.items():
                result.skipped_items[reason] = result.skipped_items.get(reason, 0) + n
            record["items"] = json.dumps(items, ensure_ascii=False)
            for index, it in enumerate(kept):
                kind = it["kind"]
                if kind == "reply" and row["message_id"] and row["message_id"] in replied:
                    result.skipped_items["返信済み"] = result.skipped_items.get("返信済み", 0) + 1
                    continue
                if (row["thread_key"], kind) in open_by_thread:
                    result.skipped_items["同じスレッドに開いたタスク"] = result.skipped_items.get("同じスレッドに開いたタスク", 0) + 1
                    continue
                tid = task_id_for(key, kind, index)
                if tid in tasks:
                    continue
                self.log.append("create", tid, ACTOR, self._fields(it, row), reason="メールから抽出")
                open_by_thread.add((row["thread_key"], kind))
                record["kept"] = record.get("kept", 0) + 1
                result.tasks_created += 1
            self._save(record)
            result.messages += 1
        return result

    def _fields(self, it: dict[str, Any], row: Any) -> dict[str, Any]:
        due = it.get("due")
        importance = it.get("importance_hint")
        fields: dict[str, Any] = {
            "title": str(it.get("title") or row["subject"] or "（無題）")[:80],
            "kind": "short",
            "importance": importance if importance in IMPORTANCE else "medium",
            "source": {
                "type": "mail",
                "kind": it["kind"],
                "message_id": row["message_id"],
                "thread_key": row["thread_key"],
                "account": row["account"],
                "subject": row["subject"],
                "from": row["from_name"] or row["from_addr"],
                "quote": str(it.get("quote") or "")[:300],
            },
        }
        if isinstance(due, str) and _DUE_RE.match(due):
            fields["due"] = due
        return fields

    def _save(self, record: dict[str, Any]) -> None:
        columns = ", ".join(record)
        self.store.conn.execute(
            f"INSERT OR REPLACE INTO extractions ({columns}) VALUES ({', '.join('?' for _ in record)})", tuple(record.values())
        )
        self.store.conn.commit()
