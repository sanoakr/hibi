"""タスクに関連する kioku の会話（hibi.related）の試験。kioku は偽物、合成データのみ。"""
from __future__ import annotations

import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from hibi import kioku, related
from hibi.secrets import write_secret
from hibi.store import Store
from hibi.tasks.log import TaskLog
from hibi.web import build_app
from hibi.web.auth import COOKIE_NAME, session_cookie

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 27, 9, 0, tzinfo=JST)
SID = "11111111-2222-3333-4444-555555555555"
HIT = {"session_id": SID, "title": "査読の締切の相談", "one_line": "IEEE の査読を引き受けた", "project": "p",
       "started_at": "2026-11-20T10:00:00", "snippet": "…査読…"}


class FakeKioku:
    """GET /v1/search の偽物。問いごとに返す会話を決める。"""

    def __init__(self, answers: dict[str, list[dict]] | None = None, error: Exception | None = None):
        self.answers, self.error, self.queries = answers or {}, error, []

    def __call__(self, req, timeout):
        if self.error:
            raise self.error
        q = parse_qs(urlparse(req.full_url).query)["q"][0]
        self.queries.append(q)
        return io.BytesIO(json.dumps({"sessions": self.answers.get(q, [])}).encode())


@pytest.fixture
def home(tmp_path: Path) -> Path:
    write_secret(tmp_path, kioku.TOKEN_SECRET, "secret-token")
    return tmp_path


def _task(home: Path, tid: str, title: str, **fields) -> None:
    TaskLog(home).append("create", tid, "llm:extract-v1", {"title": title, **fields})


@pytest.mark.parametrize("title, terms", [
    ("IEEE TNNLS の査読を返す", ["TNNLS", "IEEE", "査読"]),
    ("科研費の報告書を提出", ["科研費", "報告書"]),         # 同じ長さなら題の順。「提出」はありふれた語なので除く
    ("Ｚｏｏｍ会議の日程を確認", ["Zoom"]),                 # 全角は半角にそろえる。会議・日程・確認は除く
    ("2026年度 学年歴 の確認", ["学年歴", "年度"]),         # 数だけの語は除く
    ("zoom と Zoom", ["zoom"]),                           # 大文字小文字の違いは 1 語
    ("確認", []),
])
def test_terms_come_from_the_title_only(title: str, terms: list[str]) -> None:
    assert related.terms_for(title) == terms


def test_refresh_looks_up_open_tasks_and_keeps_results(home: Path, monkeypatch) -> None:
    fake = FakeKioku({"TNNLS IEEE 査読": [HIT]})
    monkeypatch.setattr(kioku, "urlopen", fake)
    _task(home, "t1", "IEEE TNNLS の査読を返す",
          source={"type": "mail", "from": "Editor <ed@example.com>", "subject": "Review request #123"})
    _task(home, "t2", "確認")  # 語が作れない：引かずに空を置く
    store = Store.memory()
    out = related.refresh(home, store, TaskLog(home).tasks().values(), NOW)
    assert (out.looked_up, out.with_hits, out.unavailable) == (1, 1, "")
    # 送るのは題から作った語だけ（相手・件名は送らない）
    assert fake.queries == ["TNNLS IEEE 査読"]
    rows = store.related_rows(["t1", "t2"])
    assert rows["t1"]["sessions"] == [{"session_id": SID, "title": "査読の締切の相談", "one_line": "IEEE の査読を引き受けた",
                                       "started_at": "2026-11-20"}]
    assert rows["t2"]["sessions"] == [] and rows["t2"]["terms"] == ""
    # 新しいうちは引き直さない。7 日を過ぎたら、題が変わったら引き直す
    assert related.refresh(home, store, TaskLog(home).tasks().values(), NOW + timedelta(days=6)).looked_up == 0
    assert related.refresh(home, store, TaskLog(home).tasks().values(), NOW + timedelta(days=8)).looked_up == 1
    TaskLog(home).append("update", "t1", "user", {"title": "TNNLS の査読"})
    related.refresh(home, store, TaskLog(home).tasks().values(), NOW + timedelta(days=8))
    assert fake.queries[-1] == "TNNLS 査読"


def test_refresh_falls_back_to_two_terms(home: Path, monkeypatch) -> None:
    fake = FakeKioku({"TNNLS IEEE": [HIT]})
    monkeypatch.setattr(kioku, "urlopen", fake)
    _task(home, "t1", "IEEE TNNLS の査読を返す")
    store = Store.memory()
    related.refresh(home, store, TaskLog(home).tasks().values(), NOW)
    assert fake.queries == ["TNNLS IEEE 査読", "TNNLS IEEE"] and store.related_rows(["t1"])["t1"]["sessions"][0]["session_id"] == SID


def test_refresh_stops_when_kioku_is_unavailable_and_retries_later(home: Path, monkeypatch) -> None:
    monkeypatch.setattr(kioku, "urlopen", FakeKioku(error=urllib.error.URLError("down")))
    _task(home, "t1", "科研費の報告書を提出")
    store = Store.memory()
    out = related.refresh(home, store, TaskLog(home).tasks().values(), NOW)
    assert out.unavailable == "URLError" and store.related_rows(["t1"]) == {}


def test_refresh_without_token_does_nothing_and_closed_tasks_are_pruned(tmp_path: Path, monkeypatch) -> None:
    fake = FakeKioku()
    monkeypatch.setattr(kioku, "urlopen", fake)
    _task(tmp_path, "t1", "科研費の報告書を提出")
    store = Store.memory()
    store.put_related("t1", "科研費 報告書", [], NOW.isoformat())
    store.put_related("gone", "x", [], NOW.isoformat())
    out = related.refresh(tmp_path, store, TaskLog(tmp_path).tasks().values(), NOW)
    assert fake.queries == [] and out.removed == 1 and set(store.related_rows(["t1", "gone"])) == {"t1"}
    TaskLog(tmp_path).append("complete", "t1", "user")
    related.refresh(tmp_path, store, TaskLog(tmp_path).tasks().values(), NOW)
    assert store.related_rows(["t1"]) == {}


def test_bad_session_ids_are_dropped(home: Path, monkeypatch) -> None:
    monkeypatch.setattr(kioku, "urlopen", FakeKioku({"x": [HIT, {**HIT, "session_id": "../../evil\"><script>"}]}))
    assert [s["session_id"] for s in kioku.search_sessions(home, "x")] == [SID]


def test_today_shows_related_sessions_with_links_to_kioku(home: Path) -> None:
    _task(home, "t1", "IEEE TNNLS の査読を返す", due="2026-11-28")
    store = Store.open(home)
    store.put_related("t1", "TNNLS IEEE 査読", [{"session_id": SID, "title": "査読の<b>相談</b>", "one_line": "", "started_at": "2026-11-20"}],
                      NOW.isoformat())
    store.close()
    client = TestClient(build_app(home, token="tok", allowed_users={"me@example.com"}, now_fn=lambda: NOW),
                        base_url="http://testserver", follow_redirects=False)
    client.cookies.set(COOKIE_NAME, session_cookie("tok"))
    page = client.get("/ui/today")
    assert page.status_code == 200 and "関連する会話" in page.text
    assert f'href="/ui/sessions/{SID}"' in page.text and "<b>相談</b>" not in page.text
    # 操作のあとに描き直した行にも出る
    r = client.post("/ui/api/tasks/t1/importance", data={"value": "high"},
                    headers={"x-hibi-ui": "1", "origin": "http://testserver"})
    assert r.status_code == 200 and f'href="/ui/sessions/{SID}"' in r.text
