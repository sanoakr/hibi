"""タスクを自動で済みにする規則（design.md §6.4）。書き手は rule で、記録に残り、人が開き直せる。

- メールから作った「返信が要る」は、自分の返信（送信済みの控え）が現れたら済みにする
- メールから作った「会議」は、その日を過ぎたら済みにする
- システムのアラートから作ったタスクは、そのあとに「直った」知らせが届いたら済みにする。件名の組は本人が書く
  `~/.hibi/alerts.toml`（例は alerts.example.toml）。無ければこの規則は働かない
"""
from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from hibi.config import ConfigError
from hibi.store import Store
from hibi.tasks.log import TaskLog


@dataclass(frozen=True)
class AlertRule:
    """アラートの件名と、それが直ったときに届く件名の組。

    `key` は両方の件名から取る括りの名前（コース名など）。両方に `key` があるときは同じ値のものだけを結ぶ。
    """

    prefix: str
    alert: re.Pattern[str]
    recovery: re.Pattern[str]
    key: re.Pattern[str] | None = None


ALERTS_FILE = "alerts.toml"


def _pattern(where: str, name: str, value: object) -> re.Pattern[str]:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where}: `{name}` は空でない文字列（正規表現）にしてください")
    try:
        return re.compile(value)
    except re.error as exc:
        raise ConfigError(f"{where}: `{name}` を正規表現として読めません: {exc}") from exc


def load_alert_rules(home: Path) -> tuple[AlertRule, ...]:
    """`~/.hibi/alerts.toml` の [[rule]]（prefix・alert・recovery、任意で key）を読む。ファイルが無ければ規則は無し。"""
    path = home / ALERTS_FILE
    if not path.exists():
        return ()
    with path.open("rb") as fh:
        try:
            data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: TOML として読めません: {exc}") from exc
    rules = []
    for i, table in enumerate(data.get("rule", [])):
        where = f"{path.name} の [[rule]] {i + 1} 件目"
        prefix = table.get("prefix")
        if not isinstance(prefix, str) or not prefix:
            raise ConfigError(f"{where}: `prefix`（件名の先頭）が必要です")
        key = _pattern(where, "key", table["key"]) if "key" in table else None
        rules.append(AlertRule(prefix, _pattern(where, "alert", table.get("alert")), _pattern(where, "recovery", table.get("recovery")), key))
    return tuple(rules)


def _key_of(pattern: re.Pattern[str], subject: str) -> str | None:
    match = pattern.search(subject)
    return next((g for g in match.groups() if g), None) if match else None


def _recovered(rule: AlertRule, alert_subject: str, later_subjects: list[str]) -> bool:
    if not rule.alert.search(alert_subject):
        return False
    alert_key = _key_of(rule.key, alert_subject) if rule.key else None
    for subject in later_subjects:
        if not rule.recovery.search(subject):
            continue
        recovery_key = _key_of(rule.key, subject) if rule.key else None
        if alert_key is None or recovery_key is None or alert_key == recovery_key:
            return True
    return False


def _alert_recovered(store: Store, source: dict[str, object], alert_rules: Sequence[AlertRule]) -> bool:
    subject = str(source.get("subject") or "")
    message_id = str(source.get("message_id") or "")
    rules = [r for r in alert_rules if subject.startswith(r.prefix) and r.alert.search(subject)]
    received = store.received_at_of(message_id) if rules and message_id else None
    if received is None:
        return False
    later = store.subjects_since(rules[0].prefix, received)
    return any(_recovered(rule, subject, later) for rule in rules)


def auto_close(log: TaskLog, store: Store, now: datetime, alert_rules: Sequence[AlertRule] = ()) -> dict[str, int]:
    replied = store.replied_message_ids()
    counts = {"返信を送った": 0, "日付が過ぎた": 0, "直った知らせが届いた": 0}
    for task in log.tasks().values():
        if not task.is_open or task.source.get("type") != "mail":
            continue
        kind = task.source.get("kind")
        if kind == "reply" and task.source.get("message_id") in replied:
            log.append("complete", task.id, "rule", reason="返信を送った")
            counts["返信を送った"] += 1
        elif kind == "meeting" and task.due:
            due = task.due_at(now.tzinfo)
            if due is not None and due.date() < now.date():
                log.append("complete", task.id, "rule", reason="日付が過ぎた")
                counts["日付が過ぎた"] += 1
        elif alert_rules and _alert_recovered(store, task.source, alert_rules):
            log.append("complete", task.id, "rule", reason="直った知らせが届いた")
            counts["直った知らせが届いた"] += 1
    return counts
