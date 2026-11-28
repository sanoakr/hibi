"""`hibi task ...`：タスクの手の操作（書き手は user）。"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import date, datetime, timedelta

from hibi.config import hibi_home
from hibi.tasks.log import TaskLog, new_task_id
from hibi.tasks.model import (
    IMPORTANCE,
    IMPORTANCE_LABELS,
    KIND_MARKS,
    KINDS,
    URGENCY_LABELS,
    Task,
    sort_key,
    urgency,
)
from hibi.tasks.recurring import generate, load_templates

EXIT_OK = 0
EXIT_ERROR = 1
_DUE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?$")
_RELATIVE = {"today": 0, "今日": 0, "tomorrow": 1, "明日": 1}


def parse_due(value: str | None, today: date) -> str | None:
    """期限：YYYY-MM-DD、YYYY-MM-DDTHH:MM、today / tomorrow、+N（N 日後）。"""
    if value is None or value == "":
        return None
    if value in _RELATIVE:
        return (today + timedelta(days=_RELATIVE[value])).isoformat()
    if value.startswith("+") and value[1:].isdigit():
        return (today + timedelta(days=int(value[1:]))).isoformat()
    if not _DUE_RE.match(value):
        raise SystemExit(f"期限の形が違います: {value}（YYYY-MM-DD、YYYY-MM-DDTHH:MM、today、+3 など）")
    return value


def line(task: Task, now: datetime) -> str:
    level = urgency(task, now)
    marks = [KIND_MARKS.get(task.kind, "●"), f"［{URGENCY_LABELS[level]}］", f"重要度{IMPORTANCE_LABELS[task.importance]}"]
    if task.status == "waiting":
        marks.append("［待］")
    if task.stale(now):
        marks.append("［滞］")
    due = f" 期限 {task.due}" if task.due else ""
    return f"{task.id[-8:]} {' '.join(marks)} {task.title}{due}"


def cmd_add(args: argparse.Namespace) -> int:
    log = TaskLog(hibi_home())
    fields = {"title": args.title, "kind": args.kind, "importance": args.importance, "source": {"type": "manual"}}
    due = parse_due(args.due, date.today())
    if due:
        fields["due"] = due
    if args.estimate:
        fields["estimate_minutes"] = args.estimate
    if args.parent:
        fields["parent_id"] = log.find(args.parent).id
    tid = new_task_id()
    log.append("create", tid, "user", fields)
    print(f"足しました: {tid}")
    return EXIT_OK


def cmd_list(args: argparse.Namespace) -> int:
    log = TaskLog(hibi_home())
    now = datetime.now().astimezone()
    tasks = [t for t in log.tasks().values() if (args.all or (t.is_open and not t.snoozed(now)))]
    for task in sorted(tasks, key=lambda t: sort_key(t, now)):
        print(line(task, now) + ("" if task.is_open else f"（{task.status}）"))
    if not tasks:
        print("タスクはありません")
    return EXIT_OK


def _op(op: str, fields_from_args=None):  # type: ignore[no-untyped-def]
    def run(args: argparse.Namespace) -> int:
        log = TaskLog(hibi_home())
        task = log.find(args.id)
        fields = fields_from_args(args) if fields_from_args else None
        log.append(op, task.id, "user", fields, reason=getattr(args, "reason", "") or "")
        print(f"{op}: {task.id}")
        return EXIT_OK

    return run


def _update_fields(args: argparse.Namespace) -> dict[str, object]:
    fields: dict[str, object] = {}
    if args.title:
        fields["title"] = args.title
    if args.due is not None:
        fields["due"] = parse_due(args.due, date.today())
    if args.importance:
        fields["importance"] = args.importance
    if args.estimate is not None:
        fields["estimate_minutes"] = args.estimate
    if args.status:
        fields["status"] = args.status
    if args.note:
        fields["note"] = args.note
    if not fields:
        raise SystemExit("変える値を 1 つ以上指定してください")
    return fields


def cmd_recur(args: argparse.Namespace) -> int:
    home = hibi_home()
    n = generate(TaskLog(home), load_templates(home), date.today())
    print(f"周期タスクの回を {n} 件作りました")
    return EXIT_OK


def task_stats(events: list[dict], since: str) -> dict[str, object]:  # type: ignore[type-arg]
    """使われ方の集計（design.md §7.3 ⑥）。人が「不要」にした自動のタスク＝誤検出、人が足したタスク＝見逃しの目安。"""
    from collections import Counter

    created_by: dict[str, str] = {}
    counts: Counter[str] = Counter()
    for ev in events:
        if ev.get("ts", "") < since:
            if ev.get("op") == "create":
                created_by[ev["task_id"]] = ev.get("actor", "")
            continue
        tid, op, actor = ev.get("task_id"), ev.get("op"), ev.get("actor", "")
        if op == "create":
            created_by[tid] = actor
            counts[f"作成:{actor.split(':')[0]}"] += 1
        elif op == "dismiss" and created_by.get(tid, "").startswith("llm"):
            counts["不要にした自動のタスク"] += 1
        elif op == "complete":
            counts[f"済み:{'規則' if actor == 'rule' else '人'}"] += 1
    llm = counts["作成:llm"]
    return {"since": since, "counts": dict(counts),
            "dismiss_rate": round(counts["不要にした自動のタスク"] / llm, 3) if llm else None}


def cmd_stats(args: argparse.Namespace) -> int:
    import json

    since = (date.today() - timedelta(days=args.days)).isoformat()
    print(json.dumps(task_stats(TaskLog(hibi_home()).events(), since), ensure_ascii=False, indent=1))
    return EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    task = sub.add_parser("task", help="タスクの操作（design.md §6）")
    ts = task.add_subparsers(dest="task_command", required=True)
    add = ts.add_parser("add", help="タスクを足す")
    add.add_argument("title")
    add.add_argument("--due", help="YYYY-MM-DD、YYYY-MM-DDTHH:MM、today、tomorrow、+3")
    add.add_argument("--kind", choices=KINDS, default="short")
    add.add_argument("--importance", choices=IMPORTANCE, default="medium")
    add.add_argument("--estimate", type=int, help="見積もり（分）")
    add.add_argument("--parent", help="長期タスクの子にするときの親の id")
    add.set_defaults(func=cmd_add)
    ls = ts.add_parser("list", help="開いているタスク（緊急度・重要度の順）")
    ls.add_argument("--all", action="store_true", help="済み・取りやめ・先送りも出す")
    ls.set_defaults(func=cmd_list)
    for name, op, help_text in (
        ("done", "complete", "済みにする"),
        ("cancel", "cancel", "取りやめる"),
        ("dismiss", "dismiss", "不要（自動で作られたものが要らなかった。誤検出として数える）"),
        ("reopen", "reopen", "開き直す"),
    ):
        p = ts.add_parser(name, help=help_text)
        p.add_argument("id")
        p.add_argument("--reason", default="")
        p.set_defaults(func=_op(op))
    snooze = ts.add_parser("snooze", help="日付まで隠す")
    snooze.add_argument("id")
    snooze.add_argument("--until", required=True)
    snooze.set_defaults(func=_op("snooze", lambda a: {"until": parse_due(a.until, date.today())}))
    upd = ts.add_parser("update", help="値を変える")
    upd.add_argument("id")
    upd.add_argument("--title")
    upd.add_argument("--due")
    upd.add_argument("--importance", choices=IMPORTANCE)
    upd.add_argument("--estimate", type=int)
    upd.add_argument("--status", choices=("todo", "doing", "waiting"))
    upd.add_argument("--note")
    upd.set_defaults(func=_op("update", _update_fields))
    recur = ts.add_parser("recur", help="周期のひな形（~/.hibi/recurring.toml）から回を作る")
    recur.set_defaults(func=cmd_recur)
    stats = ts.add_parser("stats", help="使われ方（自動のタスクを不要にした割合など）。件数だけ")
    stats.add_argument("--days", type=int, default=30)
    stats.set_defaults(func=cmd_stats)
