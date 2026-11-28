"""kioku の日ごとのまとめを読む（hibi.kioku）と、ブリーフィング・今日の画面への表示の試験。kioku は偽物。"""
from __future__ import annotations

import io
import json
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from hibi import kioku
from hibi.brief import _sections, build_briefing, render_html, render_text
from hibi.secrets import write_secret
from hibi.store import Store
from hibi.web import build_app
from hibi.web.auth import COOKIE_NAME, session_cookie

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 26, 6, 30, tzinfo=JST)
DAY = {
    "day": "2026-11-25", "sessions": 12, "excluded": 19,
    "done": [{"theme": "Drive 整理", "text": "gws を入れ直した", "sessions": ["s1"]}],
    "pending": [{"key": "ko1", "theme": "hibi", "text": "サーバーの再起動の了承", "flags": []}],
    "decisions": [{"key": "kd1", "theme": "workspace", "text": "予算データも git 管理にする", "flags": ["conflict:kx"]},
                  {"key": "kd2", "theme": "Drive", "text": "<b>npm 版</b>にする", "flags": []}],
    "kinds": {"ko1": "reply"}, "backlog": {"days": 14, "open": 130},
}


class FakeOpen:
    def __init__(self, payload=None, error: Exception | None = None):
        self.payload, self.error, self.requests = payload, error, []

    def __call__(self, req, timeout):
        self.requests.append(req)
        if self.error:
            raise self.error
        return io.BytesIO(json.dumps(self.payload).encode())


@pytest.fixture
def home(tmp_path: Path) -> Path:
    write_secret(tmp_path, kioku.TOKEN_SECRET, "secret-token")
    return tmp_path


def test_disabled_without_token(tmp_path: Path, monkeypatch) -> None:
    fake = FakeOpen({"days": [DAY]})
    monkeypatch.setattr(kioku, "urlopen", fake)
    assert kioku.load(tmp_path, NOW.date(), 1) == ([], "") and fake.requests == []


def test_fetch_sends_token_and_parses(home: Path, monkeypatch) -> None:
    fake = FakeOpen({"days": [DAY]})
    monkeypatch.setattr(kioku, "urlopen", fake)
    monkeypatch.setenv(kioku.URL_ENV, "http://kioku.test:1/")
    days, note = kioku.load(home, NOW.date(), 3)
    req = fake.requests[0]
    assert req.full_url == "http://kioku.test:1/v1/daily?date=2026-11-25&days=3"
    assert req.get_header("Authorization") == "Bearer secret-token" and note == ""
    d = days[0]
    assert d.day == date(2026, 11, 25) and (d.sessions, d.excluded, d.backlog_open) == (12, 19, 130)
    assert d.pending[0].key == "ko1" and d.decisions[0].conflict and not d.decisions[1].conflict


@pytest.mark.parametrize("error", [urllib.error.URLError("refused"), urllib.error.HTTPError("u", 401, "x", {}, None), TimeoutError()])
def test_unreachable_kioku_gives_a_note(home: Path, monkeypatch, error: Exception) -> None:
    monkeypatch.setattr(kioku, "urlopen", FakeOpen(error=error))
    days, note = kioku.load(home, NOW.date(), 1)
    assert days == [] and note.startswith("kioku に届きませんでした")


def test_bad_payload_gives_a_note(home: Path, monkeypatch) -> None:
    monkeypatch.setattr(kioku, "urlopen", FakeOpen({"days": [{"no": "day"}]}))
    assert kioku.load(home, NOW.date(), 1)[1] == "kioku に届きませんでした（応答の形が違う）"


def test_briefing_shows_the_day(tmp_path: Path) -> None:
    store = Store.open(tmp_path)
    try:
        b = build_briefing(store, set(), now=NOW, ai_days=[kioku.parse_day(DAY)])
        note = build_briefing(store, set(), now=NOW, ai_note="kioku に届きませんでした（URLError）")
    finally:
        store.close()
    sections = dict(_sections(b))
    title = "AI との作業 11/25（水）（会話 12 件、定時巡回など 19 件は除く）"
    assert sections[title] == [
        "Drive 整理：gws を入れ直した", "返事待ち ［hibi］サーバーの再起動の了承",
        "確認したい決定 ［workspace］予算データも git 管理にする（食い違いの可能性）",
        "確認したい決定 ［Drive］<b>npm 版</b>にする", "溜まっている未解決 130 件（直近 14 日）"]
    assert title in render_text(b) and "&lt;b&gt;npm 版&lt;/b&gt;" in render_html(b)
    assert dict(_sections(note))["AI との作業"] == ["kioku に届きませんでした（URLError）"]


def test_today_page_shows_days(home: Path, monkeypatch) -> None:
    older = dict(DAY, day="2026-11-24", sessions=14, excluded=0, backlog={"days": 14, "open": 120})
    fake = FakeOpen({"days": [DAY, older]})
    monkeypatch.setattr(kioku, "urlopen", fake)
    Store.open(home).close()
    client = TestClient(build_app(home, token="t", allowed_users=set(), now_fn=lambda: NOW), base_url="http://testserver",
                        follow_redirects=False)
    client.cookies.set(COOKIE_NAME, session_cookie("t"))
    page = client.get("/ui/today").text
    assert "days=3" in fake.requests[0].full_url
    assert "AI との作業 11/25（水）" in page and "AI との作業 11/24（火）" in page
    assert page.count("<details open>") == 1 and "食い違いの可能性" in page
    assert "&lt;b&gt;npm 版&lt;/b&gt;" in page and "<b>npm 版</b>" not in page
    assert "溜まっている未解決 130 件" in page and "120 件" not in page


KEY = "0123456789abcdef0123456789abcdef"
CSRF = {"x-hibi-ui": "1", "origin": "http://testserver"}


class FakeHTTPError(urllib.error.HTTPError):
    def __init__(self, code: int, body: dict):
        super().__init__("http://kioku.test/v1/corrections", code, "x", {}, io.BytesIO(json.dumps(body).encode()))


def test_send_correction_posts_json_with_token(home: Path, monkeypatch) -> None:
    fake = FakeOpen({"id": "note-1", "duplicate": False})
    monkeypatch.setattr(kioku, "urlopen", fake)
    assert kioku.send_correction(home, KEY, "changed", " 正しい文 ")["id"] == "note-1"
    req = fake.requests[0]
    assert req.full_url.endswith("/v1/corrections") and req.get_method() == "POST"
    assert req.get_header("Authorization") == "Bearer secret-token"
    assert json.loads(req.data) == {"key": KEY, "action": "changed", "actor": "hibi", "text": "正しい文"}


@pytest.mark.parametrize("key,action,text", [("short", "wrong", None), (KEY, "delete", None), (KEY, "changed", None),
                                             (KEY, "wrong", "文"), (KEY, "changed", "x" * 301)])
def test_send_correction_rejects_bad_input(home: Path, key: str, action: str, text: str | None) -> None:
    with pytest.raises(ValueError):
        kioku.send_correction(home, key, action, text)


def test_send_correction_reports_refusal(home: Path, monkeypatch) -> None:
    monkeypatch.setattr(kioku, "urlopen", FakeOpen(error=FakeHTTPError(400, {"error": "対象の記述が無い"})))
    with pytest.raises(kioku.KiokuUnavailable, match="HTTP 400：対象の記述が無い"):
        kioku.send_correction(home, KEY, "wrong")


def _ui(home: Path) -> TestClient:
    Store.open(home).close()
    client = TestClient(build_app(home, token="t", allowed_users=set(), now_fn=lambda: NOW), base_url="http://testserver",
                        follow_redirects=False)
    client.cookies.set(COOKIE_NAME, session_cookie("t"))
    return client


def test_today_page_has_correction_buttons(home: Path, monkeypatch) -> None:
    day = dict(DAY, pending=[dict(DAY["pending"][0], key=KEY)], decisions=[dict(DAY["decisions"][0], key=KEY.replace("0", "f"))])
    monkeypatch.setattr(kioku, "urlopen", FakeOpen({"days": [day]}))
    page = _ui(home).get("/ui/today").text
    assert f"/ui/api/kioku/{KEY}/resolved" in page and f"/ui/api/kioku/{KEY}/task" in page
    other = KEY.replace("0", "f")
    assert f"/ui/api/kioku/{other}/proposal" in page and f"/ui/api/kioku/{other}/changed" in page
    assert f"/ui/api/kioku/{other}/resolved" not in page  # 決定に「片付いた」は出さない
    # ボタンの名前と説明、欄の一言（合っていれば何もしない）
    assert ">決めていない</button>" in page and "提案だった" not in page
    assert f'title="{kioku.CORRECTION_HELP["proposal"]}"' in page and f'title="{kioku.CORRECTION_HELP["changed"]}"' in page
    assert "押さなくても数日で欄から消える" in page
    assert f"/ui/api/kioku/{other}/confirmed" in page and f"/ui/api/kioku/{other}/done" in page
    assert f"/ui/api/kioku/{KEY}/confirmed" not in page  # 返事待ちには出さない


def test_correction_button_sends_to_kioku(home: Path, monkeypatch) -> None:
    fake = FakeOpen({"id": "note-1", "duplicate": False})
    monkeypatch.setattr(kioku, "urlopen", fake)
    client = _ui(home)
    r = client.post(f"/ui/api/kioku/{KEY}/resolved", data={"label": "サーバーの再起動の了承"}, headers=CSRF)
    assert r.status_code == 200 and "訂正しました（片付いた）" in r.text and "サーバーの再起動の了承" in r.text
    assert json.loads(fake.requests[0].data)["action"] == "resolved"
    r = client.post(f"/ui/api/kioku/{KEY}/done", data={"label": "再起動"}, headers=CSRF)
    assert r.status_code == 200 and "確認しました（済んだ）" in r.text and json.loads(fake.requests[1].data)["action"] == "done"
    assert client.post(f"/ui/api/kioku/{KEY}/resolved", headers={}).status_code in (400, 403)  # CSRF の印が無い
    assert client.post("/ui/api/kioku/bad/resolved", headers=CSRF).status_code == 400
    assert client.post(f"/ui/api/kioku/{KEY}/delete", headers=CSRF).status_code == 400
    assert client.post(f"/ui/api/kioku/{KEY}/changed", data={"text": ""}, headers=CSRF).status_code == 400
    monkeypatch.setattr(kioku, "urlopen", FakeOpen(error=urllib.error.URLError("down")))
    assert client.post(f"/ui/api/kioku/{KEY}/wrong", headers=CSRF).status_code == 502


def test_make_task_from_pending(home: Path, monkeypatch) -> None:
    fake = FakeOpen({})
    monkeypatch.setattr(kioku, "urlopen", fake)
    client = _ui(home)
    r = client.post(f"/ui/api/kioku/{KEY}/task", data={"title": "サーバーの再起動の了承"}, headers=CSRF)
    assert r.status_code == 200 and "タスクにしました" in r.text and fake.requests == []  # kioku には送らない
    from hibi.tasks.log import TaskLog

    [task] = TaskLog(home).tasks().values()
    assert task.title == "サーバーの再起動の了承" and task.source == {"type": "kioku", "key": KEY} and task.created_by == "user"
