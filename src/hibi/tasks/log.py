"""タスクの操作の記録 `~/.hibi/task-events.jsonl`（正本、追記だけ。design.md §4）。"""
from __future__ import annotations

import fcntl
import json
import os
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

from hibi.tasks.model import OPS, Task, replay

EVENTS_FILE = "task-events.jsonl"
TASK_ID_BYTES = 4


def new_task_id(prefix: str = "t") -> str:
    return f"{prefix}-{datetime.now():%Y%m%d}-{secrets.token_hex(TASK_ID_BYTES)}"


class TaskLog:
    """記録の読み書き。追記は排他ロックをかけて 1 行ずつ行う（取り込みのジョブと CLI が同時に書いても混ざらない）。"""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.path = home / EVENTS_FILE

    def append(self, op: str, task_id: str, actor: str, fields: dict[str, Any] | None = None, reason: str = "") -> dict[str, Any]:
        if op not in OPS:
            raise ValueError(f"操作 {op!r} は使えません")
        event: dict[str, Any] = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "op": op, "task_id": task_id, "actor": actor}
        if fields:
            event["fields"] = fields
        if reason:
            event["reason"] = reason
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with open(fd, "a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
                fh.flush()
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        return event

    def events(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def tasks(self) -> dict[str, Task]:
        return replay(self.events())

    def find(self, prefix: str) -> Task:
        """id の前方一致で 1 件を探す（CLI で短く書けるように）。"""
        tasks = self.tasks()
        if prefix in tasks:
            return tasks[prefix]
        hits = [t for tid, t in tasks.items() if tid.startswith(prefix) or tid.endswith(prefix)]
        if len(hits) != 1:
            raise KeyError(f"タスク {prefix!r} が{'見つかりません' if not hits else '複数あります'}")
        return hits[0]
