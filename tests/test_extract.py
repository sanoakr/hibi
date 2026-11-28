"""本番の抽出と自動で済みにする規則の試験（偽の LLM、メモリ上の DB）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hibi.extract import Extractor, candidates, keep_items, message_key
from hibi.eval.prompts import EXTRACT_VERSION
from hibi.llm import Reply
from hibi.store import Store
from hibi.tasks.auto import auto_close
from hibi.tasks.commands import task_stats
from hibi.tasks.log import TaskLog

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 23, 9, 0, tzinfo=JST)
ME = frozenset({"me@example.jp"})
BODY = "先日の件、ご都合のよい日を教えてください。来週の金曜までに申請書を提出してください。"


def _msg(store: Store, uid: int, mid: str, *, category: str = "direct", body: str = BODY, days_ago: int = 1,
         self_sent: int = 0, in_reply_to: str = "", thread: str | None = None, frm: str = "a@example.net") -> None:
    store.insert_message({
        "account": "a", "folder": "INBOX", "folder_kind": "inbox", "uidvalidity": 1, "uid": uid, "message_id": mid,
        "in_reply_to": in_reply_to, "refs": "", "thread_key": thread or mid, "from_addr": frm, "from_name": "",
        "to_addrs": "me@example.jp", "cc_addrs": "", "subject": "件", "received_at": (NOW - timedelta(days=days_ago)).isoformat(),
        "category": category, "self_sent": self_sent, "body_text": body, "created_at": "x",
    })


class FakeLLM:
    name = "fake"

    def __init__(self, items: list[dict[str, object]]) -> None:
        self.items = items
        self.calls = 0

    def chat(self, system: str, user: str) -> Reply:
        self.calls += 1
        return Reply(json.dumps({"items": self.items}, ensure_ascii=False), 0.5)


ITEMS = [
    {"kind": "reply", "title": "都合を返す", "due": None, "importance_hint": "medium", "assignee": "me", "quote": "ご都合のよい日を教えてください。"},
    {"kind": "todo", "title": "申請書の提出", "due": "2026-11-27", "importance_hint": "high", "assignee": "me", "quote": "来週の金曜までに申請書を提出してください。"},
    {"kind": "todo", "title": "他の人の作業", "due": None, "importance_hint": "low", "assignee": "other", "quote": "先日の件"},
    {"kind": "todo", "title": "作り話", "due": "2026-13-40", "importance_hint": "low", "assignee": "me", "quote": "本文に無い文です"},
    {"kind": "fyi", "title": "参考", "due": None, "importance_hint": "low", "assignee": "me", "quote": "先日の件、"},
]


def test_keep_items_filters() -> None:
    kept, skipped = keep_items(ITEMS, {"body": BODY, "context": []})
    assert [k["title"] for k in kept] == ["都合を返す", "申請書の提出"]
    assert skipped == {"本人がやるのでない": 1, "引用が本文に無い": 1, "本人の作業でない種類": 1}


def test_extractor_creates_tasks_once(tmp_path: Path) -> None:
    store = Store.memory()
    _msg(store, 1, "<m1>")
    _msg(store, 2, "<m1>")  # 転送で重なった同じメール
    _msg(store, 3, "<old>", days_ago=30)  # 最初の 7 日より前
    _msg(store, 4, "<n1>", category="bulk")  # 抽出しない区分
    log = TaskLog(tmp_path)
    llm = FakeLLM(ITEMS)
    result = Extractor(store, log, ME, client=llm, now=NOW, available=True).run()
    assert result.messages == 1 and result.tasks_created == 2 and llm.calls == 1
    tasks = log.tasks()
    todo = next(t for t in tasks.values() if t.source["kind"] == "todo")
    assert todo.due == "2026-11-27" and todo.importance == "high" and todo.created_by == f"llm:{EXTRACT_VERSION}"
    assert todo.source["message_id"] == "<m1>" and "申請書" in todo.source["quote"]
    # 二度目は抽出しない（キャッシュ）
    assert Extractor(store, log, ME, client=llm, now=NOW, available=True).run().messages == 0 and llm.calls == 1


def test_extractor_skips_replied_and_same_thread(tmp_path: Path) -> None:
    store = Store.memory()
    _msg(store, 1, "<m1>")
    _msg(store, 2, "<s1>", self_sent=1, in_reply_to="<m1>", frm="me@example.jp", category="self")
    log = TaskLog(tmp_path)
    result = Extractor(store, log, ME, client=FakeLLM(ITEMS), now=NOW, available=True).run()
    assert result.skipped_items.get("返信済み") == 1 and result.tasks_created == 1  # todo だけ
    _msg(store, 3, "<m2>", thread="<m1>")  # 同じスレッドの続き
    result2 = Extractor(store, log, ME, client=FakeLLM(ITEMS[1:2]), now=NOW, available=True).run()
    assert result2.skipped_items.get("同じスレッドに開いたタスク") == 1 and result2.tasks_created == 0


def test_extractor_waits_when_ollama_down(tmp_path: Path) -> None:
    store = Store.memory()
    _msg(store, 1, "<m1>")
    result = Extractor(store, TaskLog(tmp_path), ME, client=FakeLLM(ITEMS), now=NOW, available=False).run()
    assert result.unavailable and result.messages == 0
    assert candidates(store, EXTRACT_VERSION, NOW - timedelta(days=7), 10)  # 印を付けないので次の回に取る


def test_auto_close_reply_and_meeting(tmp_path: Path) -> None:
    store = Store.memory()
    log = TaskLog(tmp_path)
    log.append("create", "r", "llm:x", {"title": "返信", "source": {"type": "mail", "kind": "reply", "message_id": "<m1>"}})
    log.append("create", "g", "llm:x", {"title": "会議", "due": "2026-11-20", "source": {"type": "mail", "kind": "meeting"}})
    log.append("create", "f", "llm:x", {"title": "先の会議", "due": "2026-11-30", "source": {"type": "mail", "kind": "meeting"}})
    assert auto_close(log, store, NOW) == {"返信を送った": 0, "日付が過ぎた": 1, "直った知らせが届いた": 0}
    _msg(store, 9, "<s1>", self_sent=1, in_reply_to="<m1>", frm="me@example.jp", category="self")
    assert auto_close(log, store, NOW)["返信を送った"] == 1
    tasks = log.tasks()
    assert tasks["r"].status == "done" and tasks["g"].status == "done" and tasks["f"].status == "todo"


def _alert_msg(store: Store, uid: int, mid: str, subject: str, hours_ago: int) -> None:
    store.insert_message({
        "account": "a", "folder": "INBOX", "folder_kind": "inbox", "uidvalidity": 1, "uid": uid, "message_id": mid,
        "in_reply_to": "", "refs": "", "thread_key": mid, "from_addr": "grader@example.net", "from_name": "",
        "to_addrs": "me@example.jp", "cc_addrs": "", "subject": subject,
        "received_at": (NOW - timedelta(hours=hours_ago)).isoformat(), "category": "direct", "self_sent": 0,
        "body_text": "", "created_at": "x",
    })


def _alert_task(log: TaskLog, task_id: str, mid: str, subject: str) -> None:
    log.append("create", task_id, "llm:x", {"title": "対応", "source": {
        "type": "mail", "kind": "todo", "message_id": mid, "subject": subject}})


def test_auto_close_alert_recovered(tmp_path: Path) -> None:
    import shutil

    from hibi.tasks.auto import load_alert_rules

    store = Store.memory()
    log = TaskLog(tmp_path)
    assert load_alert_rules(tmp_path) == ()  # alerts.toml が無ければ規則は無し
    shutil.copy(Path(__file__).resolve().parent.parent / "alerts.example.toml", tmp_path / "alerts.toml")
    rules = load_alert_rules(tmp_path)
    assert len(rules) == 2 and rules[1].key is not None
    stop, pr_stats1, pr_net = "[sync-bot] 同期が止まっています", "[sync-bot] stats1: コンソールでの編集の書き戻し PR", "[sync-bot] algebra: コンソールでの編集の書き戻し PR"
    _alert_msg(store, 1, "<a1>", stop, 5)
    _alert_msg(store, 2, "<a2>", pr_stats1, 5)
    _alert_msg(store, 3, "<a3>", pr_net, 5)
    _alert_task(log, "stop", "<a1>", stop)
    _alert_task(log, "p2", "<a2>", pr_stats1)
    _alert_task(log, "nw", "<a3>", pr_net)
    assert auto_close(log, store, NOW, rules)["直った知らせが届いた"] == 0
    # 直った知らせは、そのあとに届いたものだけが効く。PR の知らせはコースが合うものだけを済みにする
    _alert_msg(store, 4, "<r0>", "[sync-bot] 同期が戻りました", 6)
    assert auto_close(log, store, NOW, rules)["直った知らせが届いた"] == 0
    _alert_msg(store, 5, "<r1>", "[sync-bot] 同期が戻りました", 1)
    _alert_msg(store, 6, "<r2>", "[sync-bot] stats1: 書き戻しの PR を自動でマージしました", 1)
    assert auto_close(log, store, NOW, rules)["直った知らせが届いた"] == 2
    tasks = log.tasks()
    assert tasks["stop"].status == "done" and tasks["p2"].status == "done" and tasks["nw"].status == "todo"
    assert auto_close(log, store, NOW, rules)["直った知らせが届いた"] == 0  # 二度は済みにしない


def test_task_stats(tmp_path: Path) -> None:
    log = TaskLog(tmp_path)
    log.append("create", "a", "llm:x", {"title": "a"})
    log.append("create", "b", "llm:x", {"title": "b"})
    log.append("create", "c", "user", {"title": "c"})
    log.append("dismiss", "a", "user")
    log.append("complete", "b", "rule")
    stats = task_stats(log.events(), "2000-01-01")
    assert stats["counts"]["不要にした自動のタスク"] == 1 and stats["counts"]["作成:user"] == 1
    assert stats["dismiss_rate"] == 0.5


def test_message_key_stable() -> None:
    store = Store.memory()
    _msg(store, 1, "<m1>")
    row = store.conn.execute("SELECT * FROM messages").fetchone()
    assert message_key(row) == message_key(row) and len(message_key(row)) == 32


def test_alert_rules_reject_bad_config(tmp_path: Path) -> None:
    import pytest

    from hibi.config import ConfigError
    from hibi.tasks.auto import load_alert_rules

    (tmp_path / "alerts.toml").write_text('[[rule]]\nprefix = "[x]"\nalert = "("\nrecovery = "ok"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_alert_rules(tmp_path)
