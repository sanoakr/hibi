"""Web UI の試験（Starlette の試験用クライアント、合成データのみ）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from starlette.testclient import TestClient

from hibi.store import Store
from hibi.tasks.log import TaskLog
from hibi.web import build_app
from hibi.web.auth import COOKIE_NAME, session_cookie

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 23, 9, 0, tzinfo=JST)
TOKEN = "test-token"
USER = "me@example.com"
HOST = "testserver"
CSRF = {"x-hibi-ui": "1", "origin": f"http://{HOST}"}


def _client(home: Path) -> TestClient:
    Store.open(home).close()
    app = build_app(home, token=TOKEN, allowed_users={USER}, now_fn=lambda: NOW)
    return TestClient(app, base_url=f"http://{HOST}", follow_redirects=False)


def _authed(home: Path) -> TestClient:
    client = _client(home)
    client.cookies.set(COOKIE_NAME, session_cookie(TOKEN))
    return client


def test_requires_auth_and_login(tmp_path: Path) -> None:
    client = _client(tmp_path)
    assert client.get("/ui/today").status_code == 303
    assert client.post("/ui/login", data={"token": "wrong"}).status_code == 401
    ok = client.post("/ui/login?next=/ui/tasks", data={"token": TOKEN})
    assert ok.status_code == 303 and ok.headers["location"] == "/ui/tasks"
    assert COOKIE_NAME in ok.headers.get("set-cookie", "") and "HttpOnly" in ok.headers["set-cookie"]


def test_tailscale_header_allows_listed_user_only(tmp_path: Path) -> None:
    client = _client(tmp_path)
    assert client.get("/ui/today", headers={"tailscale-user-login": USER}).status_code == 200
    assert client.get("/ui/today", headers={"tailscale-user-login": "other@example.com"}).status_code == 303


def test_post_requires_csrf_header_and_same_origin(tmp_path: Path) -> None:
    client = _authed(tmp_path)
    assert client.post("/ui/api/tasks", data={"title": "x"}).status_code == 403
    assert client.post("/ui/api/tasks", data={"title": "x"}, headers={"x-hibi-ui": "1", "origin": "http://evil.example"}).status_code == 403
    assert client.post("/ui/api/tasks", data={"title": "x"}, headers=CSRF).status_code == 200


def test_today_shows_tasks_and_actions_write_user_events(tmp_path: Path) -> None:
    log = TaskLog(tmp_path)
    log.append("create", "t1", "llm:extract-v1", {"title": "書類を出す", "due": "2026-11-20",
               "source": {"type": "mail", "kind": "todo", "from": "事務", "subject": "提出", "quote": "出してください"}})
    client = _authed(tmp_path)
    page = client.get("/ui/today")
    assert page.status_code == 200 and "書類を出す" in page.text and "期限切れ" in page.text and "不要" in page.text
    assert 'href="https://github.com/sanoakr/hibi/blob/main/README.ja.md"' in page.text and 'rel="noopener"' in page.text
    assert 'href="/ui/"' in page.text  # 同じホストの kioku へ（base_path に依らない絶対パス）
    assert "<script>" not in page.text.split("htmx.min.js")[1]  # 件名などはエスケープされる
    # 重要度の選択に選択肢がある（今日の画面だけ空だった）
    assert '<option value="medium" selected>重要度 中</option>' in page.text
    r = client.post("/ui/api/tasks/t1/importance", data={"value": "high"}, headers=CSRF)
    assert r.status_code == 200 and "重要" in r.text
    assert client.post("/ui/api/tasks/t1/snooze", data={"days": "7"}, headers=CSRF).status_code == 200
    assert client.post("/ui/api/tasks/t1/dismiss", headers=CSRF).status_code == 200
    t = log.tasks()["t1"]
    assert t.importance == "high" and t.status == "dismissed" and t.snooze_until == "2026-11-30"
    assert all(e["actor"] == "user" for e in log.events()[1:])
    assert client.post("/ui/api/tasks/t1/explode", headers=CSRF).status_code == 400
    assert client.post("/ui/api/tasks/nope/done", headers=CSRF).status_code == 404


def test_add_task_and_filters(tmp_path: Path) -> None:
    client = _authed(tmp_path)
    r = client.post("/ui/api/tasks", data={"title": "<b>新しい</b>", "due": "+3", "importance": "low"}, headers=CSRF)
    assert r.status_code == 200 and "&lt;b&gt;新しい&lt;/b&gt;" in r.text
    assert client.post("/ui/api/tasks", data={"title": "x", "due": "来週"}, headers=CSRF).status_code == 400
    page = client.get("/ui/tasks?source=manual&urgency=week")
    assert "1 件" in page.text
    assert "0 件" in client.get("/ui/tasks?source=mail").text


def test_health_page(tmp_path: Path) -> None:
    client = _authed(tmp_path)
    page = client.get("/ui/health")
    assert page.status_code == 200 and "使われ方" in page.text


def _prefixed(home: Path) -> TestClient:
    Store.open(home).close()
    app = build_app(home, token=TOKEN, allowed_users={USER}, now_fn=lambda: NOW, base_path="/hibi")
    client = TestClient(app, base_url=f"http://{HOST}", follow_redirects=False)
    client.cookies.set(COOKIE_NAME, session_cookie(TOKEN), path="/hibi")
    return client


def test_base_path_links_redirects_and_cookie(tmp_path: Path) -> None:
    anon = TestClient(build_app(tmp_path, token=TOKEN, allowed_users={USER}, now_fn=lambda: NOW, base_path="/hibi"),
                      base_url=f"http://{HOST}", follow_redirects=False)
    # 認証がないとき、ログインへ戻す先にも接頭辞が付く（kioku の /ui へ飛ばない）
    r = anon.get("/ui/today")  # serve が接頭辞を取り除いて届けた形
    assert r.status_code == 303 and r.headers["location"] == "/hibi/ui/login?next=/hibi/ui/today"
    assert anon.get("/hibi/ui/today").headers["location"] == "/hibi/ui/login?next=/hibi/ui/today"  # 直接開いた形も同じ
    ok = anon.post("/ui/login?next=/hibi/ui/tasks", data={"token": TOKEN})
    assert ok.status_code == 303 and ok.headers["location"] == "/hibi/ui/tasks" and "Path=/hibi" in ok.headers["set-cookie"]
    # 接頭辞の無い next は受けない（外へ飛ばされない）
    assert anon.post("/ui/login?next=/ui/tasks", data={"token": TOKEN}).headers["location"] == "/hibi/ui/today"
    assert anon.post("/ui/login?next=//evil.example/x", data={"token": TOKEN}).headers["location"] == "/hibi/ui/today"
    # 入口（/）は認証のあとで、接頭辞つきの今日の画面へ送る
    assert anon.get("/").headers["location"].startswith("/hibi/ui/login")
    assert anon.get("/", headers={"tailscale-user-login": USER}).headers["location"] == "/hibi/ui/today"


def test_base_path_pages_work_with_and_without_prefix(tmp_path: Path) -> None:
    client = _prefixed(tmp_path)
    # serve が接頭辞を取り除いて届けた形（Tailscale のユーザー識別）と、接頭辞つきで直接開いた形（Cookie）
    for path, headers in (("/hibi/ui/today", {}), ("/ui/today", {"tailscale-user-login": USER})):
        page = client.get(path, headers=headers)
        assert page.status_code == 200
        assert 'href="/hibi/ui/tasks"' in page.text and 'href="/hibi/ui/static/style.css?v=' in page.text
        assert 'hx-post="/hibi/ui/api/tasks"' in page.text
        own = page.text.replace('href="/ui/" class="muted" title="kioku', "")  # kioku への意図的なリンクだけは除く
        assert 'href="/ui/' not in own and 'hx-post="/ui/' not in own  # 接頭辞の無い絶対パスが残らない
    assert client.get("/hibi/ui/static/style.css").status_code == 200
    icon = client.get("/hibi/ui/static/favicon.svg")  # 接頭辞つきでも、認証前でも配信される
    assert icon.status_code == 200 and "svg" in icon.headers["content-type"]
    assert 'rel="icon" type="image/svg+xml" href="/hibi/ui/static/favicon.svg"' in client.get("/hibi/ui/login").text
    log = TaskLog(tmp_path)
    r = client.post("/hibi/ui/api/tasks", data={"title": "接頭辞つき"}, headers={"x-hibi-ui": "1", "origin": f"http://{HOST}"})
    assert r.status_code == 200 and 'hx-post="/hibi/ui/api/tasks/' in r.text
    assert any(t.title == "接頭辞つき" for t in log.tasks().values())


def test_ui_base_path_config() -> None:
    import pytest

    from hibi.config import ConfigError, parse_config

    assert parse_config({"ui": {"base_path": "/hibi/"}}).ui_base_path == "/hibi"
    assert parse_config({}).ui_base_path == ""
    for bad in ("hibi", "/a b", "/a//b", "//x", "/hibi?x"):
        with pytest.raises(ConfigError):
            parse_config({"ui": {"base_path": bad}})


def test_today_orders_tasks_by_day_with_decreasing_prominence(tmp_path: Path) -> None:
    log = TaskLog(tmp_path)
    for tid, title, due in (("a", "今日のやつ", "2026-11-23"), ("b", "期限切れのやつ", "2026-11-20"),
                            ("c", "明日のやつ", "2026-11-24"), ("d", "週内のやつ", "2026-11-27")):
        log.append("create", tid, "user", {"title": title, "due": due})
    page = _authed(tmp_path).get("/ui/today").text
    pos = {key: page.index(key) for key in ("tier tier-1", "tier tier-2", "tier tier-3")}
    assert pos["tier tier-1"] < pos["tier tier-2"] < pos["tier tier-3"]
    tier1, tier2, tier3 = (page[pos[k]:] for k in ("tier tier-1", "tier tier-2", "tier tier-3"))
    assert page.index("今日のやつ") < page.index("明日のやつ") < page.index("週内のやつ")
    assert page.index("期限切れのやつ") < page.index("明日のやつ")  # 期限切れは今日の段
    assert "今日のやつ" in tier1 and "今日のやつ" not in page[pos["tier tier-2"]:]
    assert "明日のやつ" in tier2 and "明日のやつ" not in tier3
    assert "週内のやつ" in tier3


def test_today_ten_day_section_includes_later_tasks_within_ten_days(tmp_path: Path) -> None:
    # NOW は月曜 2026-11-23。緊急度が「先」でも、余裕が 10 日以内なら「10日以内の期限」の欄に出る（11 日先は出ない）
    log = TaskLog(tmp_path)
    for tid, title, due in (("a", "週内のやつ", "2026-11-27"), ("b", "八日先のやつ", "2026-12-01"),
                            ("c", "十日先のやつ", "2026-12-03"), ("d", "十一日先のやつ", "2026-12-04")):
        log.append("create", tid, "user", {"title": title, "due": due})
    page = _authed(tmp_path).get("/ui/today").text
    assert "10日以内の期限" in page and "今週中" not in page
    section = page[page.index("tier tier-3"):].split("tier tier-4")[0]
    assert page.index("週内のやつ") < page.index("八日先のやつ") < page.index("十日先のやつ")  # 期限の順
    for title in ("週内のやつ", "八日先のやつ", "十日先のやつ"):
        assert title in section
    assert "十一日先のやつ" not in section
    # 緊急度の印は変えない（欄の範囲だけを広げる）。八日先と十日先は「先」、週内のやつは「今週」
    row = lambda tid: section[section.index(f'id="task-{tid}"') - 80:section.index(f'id="task-{tid}"')]  # noqa: E731
    assert "u-later" in row("b") and "u-later" in row("c") and "u-week" in row("a")


def test_css_url_changes_with_its_content(tmp_path: Path) -> None:
    from hibi.web import asset_version
    css = tmp_path / "style.css"
    css.write_text("a { color: red; }")
    first = asset_version(css)
    css.write_text("a { color: blue; }")
    assert len(first) == 10 and asset_version(css) != first  # 中身が変われば URL も変わり、古い写しが使われない


def _row_task(home: Path, due: str | None = None) -> TaskLog:
    log = TaskLog(home)
    log.append("create", "t1", "user", {"title": "書類を出す"} | ({"due": due} if due else {}))
    return log


def test_snooze_shows_result_and_can_be_undone(tmp_path: Path) -> None:
    log = _row_task(tmp_path)
    client = _authed(tmp_path)
    page = client.get("/ui/tasks").text
    assert "明日また出す" in page and "1 週間後にまた出す" in page and "返事待ちにする" in page
    r = client.post("/ui/api/tasks/t1/snooze", data={"days": "7"}, headers=CSRF)
    assert "11/30（月）まで隠しました" in r.text and "元に戻す" in r.text and "snooze-warning" not in r.text
    # 隠す日を変えたときは、前の日には戻らないので「元に戻す」とは書かない
    r = client.post("/ui/api/tasks/t1/snooze", data={"days": "1"}, headers=CSRF)
    assert "11/24（火）まで隠しました" in r.text and "元に戻す" not in r.text and "隠すのをやめる" in r.text
    assert "書類を出す" not in client.get("/ui/today").text
    r = client.post("/ui/api/tasks/t1/unsnooze", headers=CSRF)
    assert "隠すのをやめました" in r.text and "まで非表示" not in r.text
    assert log.tasks()["t1"].snooze_until is None
    assert "書類を出す" in client.get("/ui/today").text


def test_other_actions_show_what_was_done(tmp_path: Path) -> None:
    _row_task(tmp_path)
    client = _authed(tmp_path)
    for path, data, expected in (
        ("status", {"value": "waiting"}, "返事待ちにしました"), ("status", {"value": "todo"}, "未着手に戻しました"),
        ("importance", {"value": "high"}, "重要度を「高」にしました"), ("done", {}, "済みにしました"), ("reopen", {}, "未着手に戻しました"),
        ("cancel", {}, "取りやめました"), ("dismiss", {}, "不要にしました"),
    ):
        r = client.post(f"/ui/api/tasks/t1/{path}", data=data, headers=CSRF)
        assert r.status_code == 200 and f'role="status">{expected}<' in r.text, path
    assert 'role="status"' not in client.get("/ui/tasks?status=all").text  # 結果の文は操作の直後だけ


def test_snoozing_past_the_due_date_warns(tmp_path: Path) -> None:
    cases = (("2026-11-26", "隠している間に期限 11/26（木）を過ぎます"), ("2026-11-20", "期限 11/20（金）を過ぎています"),
             ("2026-11-30", None))  # 期限の当日にまた出るなら、注意は要らない
    for i, (due, expected) in enumerate(cases):
        home = tmp_path / str(i)
        home.mkdir()
        _row_task(home, due)
        text = _authed(home).post("/ui/api/tasks/t1/snooze", data={"days": "7"}, headers=CSRF).text
        assert (expected in text) if expected else ("snooze-warning" not in text), due


def test_task_list_hides_snoozed_and_links_to_them(tmp_path: Path) -> None:
    log = _row_task(tmp_path)
    log.append("create", "t2", "user", {"title": "見えるほう"})
    log.append("snooze", "t1", "user", {"until": "2026-11-30"})
    client = _authed(tmp_path)
    page = client.get("/ui/tasks?source=manual").text
    assert "書類を出す" not in page and "見えるほう" in page and "隠しているもの 1 件" in page
    assert "/ui/tasks?status=snoozed&amp;kind=&amp;urgency=&amp;source=manual" in page
    hidden = client.get("/ui/tasks?status=snoozed").text
    assert "書類を出す" in hidden and "11/30（月）まで非表示" in hidden and "見えるほう" not in hidden
    assert "まで非表示" in client.get("/ui/tasks?status=all").text
    log.append("complete", "t1", "user")  # 済んだものは、隠しているものに数えない
    assert "0 件" in client.get("/ui/tasks?status=snoozed").text


def test_error_script_is_served(tmp_path: Path) -> None:
    client = _authed(tmp_path)
    assert "/ui/static/app.js?v=" in client.get("/ui/today").text
    assert "htmx:responseError" in client.get("/ui/static/app.js").text
