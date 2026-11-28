"""タスクに関連する kioku の会話を添える（design.md §10、段階 P5）。

- 検索語はタスクの題だけから作る（2026-11-27 に決定）。メールの相手・件名・本文は kioku に送らない
- 題から内容語（漢字・カタカナ・英数字の 2 文字以上の連続）を取り出し、ありふれた語を除いて、長い順に最大 3 語を AND で引く。
  当たらなければ長い 2 語で引き直す
- 引くのは取り込み（15 分ごと）のとき。開いているタスクのうち、結果が無い・題が変わった・7 日より古いものを、1 回に最大 20 件
- 結果は hibi.db の related_sessions 表に置く（タスクの正本には書かない）。閉じたタスクの行は消す
- kioku に届かなければ、その回は止めて次の回に回す（記録しないので、次の回に引き直す）
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

from hibi import kioku
from hibi.store import Store
from hibi.tasks.model import Task

MAX_TERMS = 3
FALLBACK_TERMS = 2
MIN_TERM_CHARS = 2
REFRESH_DAYS = 7
MAX_LOOKUPS_PER_RUN = 20
SHOWN = 3
# 内容語の候補：漢字（々〆ヶ を含む）・カタカナ・英数字の連続
TERM_RE = re.compile(r"[一-鿿々〆ヶ]+|[ァ-ヺー]+|[A-Za-z0-9][A-Za-z0-9._+#-]*")
NUMBER_RE = re.compile(r"^[0-9._+#-]+$")
# タスクの題によく出るが、どの会話にも当たりうる語
COMMON_TERMS = frozenset("""
確認 提出 対応 返信 連絡 依頼 送付 作成 準備 回答 参加 登録 申請 予定 締切 期限 会議 打合 打合せ 件 資料 案内 手続 手続き
修正 更新 検討 調整 共有 報告 送信 受付 記入 入力 チェック メール リマインド 対応依頼 再送 承認 日程 返事 確定 完了 開始 終了
今週 来週 今日 明日 本日 次回 当日 締め切り 必要 要確認
""".split())


@dataclass(frozen=True)
class Lookup:
    """1 回の取り込みで引いた結果。"""
    looked_up: int = 0
    with_hits: int = 0
    unavailable: str = ""
    removed: int = 0


def terms_for(title: str) -> list[str]:
    """題から検索語を作る（長い順、最大 3 語）。作れなければ空。"""
    text = unicodedata.normalize("NFKC", title or "")
    terms: dict[str, str] = {}  # 大文字小文字をそろえた鍵 → 最初に出た表記
    for m in TERM_RE.finditer(text):
        term = m.group(0).strip("._+#-")
        if len(term) < MIN_TERM_CHARS or NUMBER_RE.match(term) or term in COMMON_TERMS:
            continue
        terms.setdefault(term.lower(), term)
    # 同じ長さなら題に出た順（sorted は安定）
    return sorted(terms.values(), key=len, reverse=True)[:MAX_TERMS]


def needs_lookup(row: dict | None, terms: list[str], now: datetime) -> bool:
    if row is None or row["terms"] != " ".join(terms):
        return True
    fetched = datetime.fromisoformat(row["fetched_at"])
    return now - fetched > timedelta(days=REFRESH_DAYS)


def lookup(home: Path, terms: list[str]) -> list[dict]:
    """AND で引き、当たらなければ長い 2 語で引き直す。"""
    hits = kioku.search_sessions(home, " ".join(terms), SHOWN)
    if not hits and len(terms) > FALLBACK_TERMS:
        hits = kioku.search_sessions(home, " ".join(terms[:FALLBACK_TERMS]), SHOWN)
    return hits


def refresh(home: Path, store: Store, tasks: Iterable[Task], now: datetime) -> Lookup:
    """開いているタスクの関連する会話を引き直す。kioku のトークンが無ければ何もしない。"""
    open_tasks = [t for t in tasks if t.is_open]
    removed = store.prune_related({t.id for t in open_tasks})
    if not kioku.enabled(home):
        return Lookup(removed=removed)
    rows = store.related_rows([t.id for t in open_tasks])
    looked_up = with_hits = 0
    # 新しく作ったタスクから
    for task in sorted(open_tasks, key=lambda t: t.created_at, reverse=True):
        if looked_up >= MAX_LOOKUPS_PER_RUN:
            break
        terms = terms_for(task.title)
        if not needs_lookup(rows.get(task.id), terms, now):
            continue
        hits: list[dict] = []
        if terms:
            try:
                hits = lookup(home, terms)
            except kioku.KiokuUnavailable as exc:
                return Lookup(looked_up, with_hits, str(exc), removed)
            looked_up += 1
        store.put_related(task.id, " ".join(terms), hits, now.isoformat(timespec="seconds"))
        with_hits += bool(hits)
    return Lookup(looked_up, with_hits, "", removed)
