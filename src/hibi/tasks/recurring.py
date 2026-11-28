"""周期タスクのひな形と回の作成（design.md §6.1）。

ひな形は本人が書く `~/.hibi/recurring.toml`（正本）。繰り返しは RFC 5545 の RRULE で書く。
期限の `lead_days` 日前から回を作る。回の id は `rec-<ひな形>-<日付>` で、同じ回は二度作らない（済んだ回も作り直さない）。
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from dateutil.rrule import rrulestr

from hibi.config import ConfigError
from hibi.tasks.log import TaskLog
from hibi.tasks.model import IMPORTANCE

RECURRING_FILE = "recurring.toml"
# ジョブが止まっていた間の回も作る（この日数まで遡る）
CATCH_UP_DAYS = 7
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


@dataclass(frozen=True)
class Template:
    id: str
    title: str
    rrule: str
    lead_days: int = 3
    estimate_minutes: int | None = None
    importance: str = "medium"
    start: date | None = None

    def occurrences(self, since: date, until: date) -> list[date]:
        dtstart = datetime.combine(self.start or since - timedelta(days=366), datetime.min.time())
        rule = rrulestr(self.rrule, dtstart=dtstart)
        return [d.date() for d in rule.between(datetime.combine(since, datetime.min.time()), datetime.combine(until, datetime.max.time()), inc=True)]


def load_templates(home: Path) -> list[Template]:
    path = home / RECURRING_FILE
    if not path.exists():
        return []
    with path.open("rb") as fh:
        try:
            data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: TOML として読めません: {exc}") from exc
    templates = []
    seen: set[str] = set()
    for i, table in enumerate(data.get("template", [])):
        where = f"{path.name} の [[template]] {i + 1} 件目"
        tid = str(table.get("id", ""))
        if not _ID_RE.match(tid) or tid in seen:
            raise ConfigError(f"{where}: `id` は英小文字・数字・-・_ で、重ならないようにしてください")
        seen.add(tid)
        if not table.get("title") or not table.get("rrule"):
            raise ConfigError(f"{where}: `title` と `rrule` が必要です")
        importance = table.get("importance", "medium")
        if importance not in IMPORTANCE:
            raise ConfigError(f"{where}: `importance` は high / medium / low")
        start = table.get("start")
        tmpl = Template(
            id=tid,
            title=str(table["title"]),
            rrule=str(table["rrule"]),
            lead_days=int(table.get("lead_days", 3)),
            estimate_minutes=table.get("estimate_minutes"),
            importance=importance,
            start=start if isinstance(start, date) else (date.fromisoformat(start) if start else None),
        )
        try:
            tmpl.occurrences(date.today(), date.today())
        except (ValueError, TypeError) as exc:
            raise ConfigError(f"{where}: `rrule` を読めません: {exc}") from exc
        templates.append(tmpl)
    return templates


def instance_id(template_id: str, day: date) -> str:
    return f"rec-{template_id}-{day:%Y%m%d}"


def generate(log: TaskLog, templates: list[Template], today: date) -> int:
    """期限が `lead_days` 日以内に入った回を作る。作った数を返す。"""
    existing = log.tasks()
    created = 0
    for tmpl in templates:
        for day in tmpl.occurrences(today - timedelta(days=CATCH_UP_DAYS), today + timedelta(days=tmpl.lead_days)):
            tid = instance_id(tmpl.id, day)
            if tid in existing:
                continue
            fields = {"title": tmpl.title, "kind": "recurring", "due": day.isoformat(), "importance": tmpl.importance,
                      "template_id": tmpl.id, "source": {"type": "recurring", "template": tmpl.id}}
            if tmpl.estimate_minutes:
                fields["estimate_minutes"] = int(tmpl.estimate_minutes)
            log.append("create", tid, "rule", fields, reason="周期のひな形")
            created += 1
    return created
