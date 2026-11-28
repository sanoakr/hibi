"""評価セットを選ぶ（design.md §7.3 ①）。キャッシュ（hibi.db）の本文があるメールから、区分と長さで偏りなく選ぶ。"""
from __future__ import annotations

import json
import os
import random
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from hibi.store import Store

EVAL_DIR_NAME = "eval"
SET_FILE = "set.jsonl"
SEED = 20261121
# 区分ごとの目安の通数（合計 200）。足りない区分の分は、ほかの区分から埋める
QUOTAS = {"direct": 70, "correspondent": 30, "cc": 15, "notice": 50, "other": 35}
CONTEXT_MESSAGES = 2
LENGTH_BINS = 3


def eval_dir(home: Path, set_id: str) -> Path:
    path = home / EVAL_DIR_NAME / set_id
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(home / EVAL_DIR_NAME, 0o700)
    return path


def write_private_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _candidates(store: Store) -> dict[str, list[Any]]:
    """区分ごとの候補（Message-ID で 1 通にまとめる）。"""
    seen: set[str] = set()
    by_cat: dict[str, list[Any]] = defaultdict(list)
    rows = store.conn.execute(
        "SELECT * FROM messages WHERE folder_kind = 'inbox' AND body_text IS NOT NULL AND length(body_text) > 20 "
        f"AND category IN ({', '.join('?' for _ in QUOTAS)}) ORDER BY received_at",
        tuple(QUOTAS),
    )
    for row in rows:
        key = row["message_id"] or f"row{row['id']}"
        if key in seen:
            continue
        seen.add(key)
        by_cat[row["category"]].append(row)
    return by_cat


def _stratified(rows: list[Any], count: int, rng: random.Random) -> list[Any]:
    """長さの三分位ごとに均等に選ぶ。"""
    if len(rows) <= count:
        return list(rows)
    ordered = sorted(rows, key=lambda r: len(r["body_text"]))
    size = len(ordered)
    bins = [ordered[i * size // LENGTH_BINS : (i + 1) * size // LENGTH_BINS] for i in range(LENGTH_BINS)]
    picked: list[Any] = []
    for i, part in enumerate(bins):
        want = count // LENGTH_BINS + (1 if i < count % LENGTH_BINS else 0)
        picked.extend(rng.sample(part, min(want, len(part))))
    return picked


def _context(store: Store, row: Any) -> list[dict[str, str]]:
    if not row["thread_key"]:
        return []
    prev = store.conn.execute(
        "SELECT from_name, from_addr, received_at, body_text FROM messages WHERE thread_key = ? AND received_at < ? "
        "AND body_text IS NOT NULL ORDER BY received_at DESC LIMIT ?",
        (row["thread_key"], row["received_at"], CONTEXT_MESSAGES),
    ).fetchall()
    return [{"from": p["from_name"] or p["from_addr"], "date": p["received_at"][:16], "body": p["body_text"]} for p in reversed(prev)]


def _position(row: Any, self_addresses: frozenset[str]) -> str:
    to = set((row["to_addrs"] or "").split(","))
    cc = set((row["cc_addrs"] or "").split(","))
    if to & self_addresses:
        return "To"
    if cc & self_addresses:
        return "CC"
    return "宛先に無い（Bcc・メーリングリスト・別名）"


def build_set(store: Store, self_addresses: frozenset[str], total: int = sum(QUOTAS.values())) -> list[dict[str, Any]]:
    rng = random.Random(SEED)
    by_cat = _candidates(store)
    scale = total / sum(QUOTAS.values())
    quotas = {cat: round(q * scale) for cat, q in QUOTAS.items()}
    picked: dict[str, list[Any]] = {cat: _stratified(by_cat.get(cat, []), q, rng) for cat, q in quotas.items()}
    shortfall = total - sum(len(v) for v in picked.values())
    # 足りない分は、候補の多い区分から埋める
    for cat in sorted(by_cat, key=lambda c: len(by_cat[c]) - len(picked[c]), reverse=True):
        if shortfall <= 0:
            break
        rest = [r for r in by_cat[cat] if r not in picked[cat]]
        extra = rng.sample(rest, min(shortfall, len(rest)))
        picked[cat].extend(extra)
        shortfall -= len(extra)
    items: list[dict[str, Any]] = []
    for cat in QUOTAS:
        for row in picked[cat]:
            items.append(
                {
                    "category": cat,
                    "rowid": row["id"],
                    "message_id": row["message_id"],
                    "position": _position(row, self_addresses),
                    "received_at": row["received_at"],
                    "from_name": row["from_name"] or "",
                    "from_addr": row["from_addr"] or "",
                    "to": row["to_addrs"] or "",
                    "cc": row["cc_addrs"] or "",
                    "subject": row["subject"] or "",
                    "body": row["body_text"],
                    "context": _context(store, row),
                }
            )
    rng.shuffle(items)
    for i, item in enumerate(items, 1):
        item["eval_id"] = f"e{i:03d}"
    return items


def new_set_id() -> str:
    return datetime.now().strftime("set-%Y%m%d-%H%M")
