"""Demo data and demo Web UI (hibi.demo). Everything is fictional; nothing touches ~/.hibi or the network."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from hibi import cli, demo, kioku
from hibi.tasks.log import TaskLog
from hibi.web import build_app
from hibi.web.auth import COOKIE_NAME, session_cookie

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=JST)  # a Wednesday
HOST = "testserver"
CSRF = {"x-hibi-ui": "1", "origin": f"http://{HOST}"}
# Domains that may appear in the demo data: reserved example domains only
ALLOWED_DOMAIN = re.compile(r"@(?:[a-z0-9-]+\.)*example\.(?:com|org|net)\b")


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    return demo.build_demo_home(tmp_path / "home", NOW)


@pytest.fixture()
def client(home: Path):
    stub = demo.start_kioku_stub()
    try:
        app = build_app(home, token=demo.DEMO_TOKEN, allowed_users=set(), now_fn=lambda: NOW)
        c = TestClient(app, base_url=f"http://{HOST}", follow_redirects=False)
        c.cookies.set(COOKIE_NAME, session_cookie(demo.DEMO_TOKEN))
        yield c
    finally:
        stub.shutdown()


def test_build_creates_expected_files_with_private_permissions(home: Path) -> None:
    for name in ("hibi.db", "task-events.jsonl", "health.jsonl", demo.DEMO_MARKER):
        assert (home / name).exists()
    assert (home / "secrets" / kioku.TOKEN_SECRET).stat().st_mode & 0o077 == 0
    assert home.stat().st_mode & 0o077 == 0
    tasks = TaskLog(home).tasks()
    assert len([t for t in tasks.values() if t.is_open]) >= 10
    assert {t.kind for t in tasks.values()} == {"short", "long", "recurring"}


def test_build_refuses_a_non_empty_directory_and_the_real_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "x").write_text("x")
    with pytest.raises(demo.DemoError):
        demo.build_demo_home(busy, NOW)
    real = tmp_path / "real"
    monkeypatch.setenv("HIBI_HOME", str(real))
    with pytest.raises(demo.DemoError):
        demo.build_demo_home(real, NOW)
    assert not real.exists()


def test_cli_build_and_error_exit_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["demo", "build", str(tmp_path / "d")]) == 0
    assert cli.main(["demo", "build", str(tmp_path / "d")]) == cli.EXIT_ERROR  # no longer empty
    assert "not empty" in capsys.readouterr().err


def test_demo_data_is_fictional(home: Path) -> None:
    """Every mail address in the demo files is on a reserved example domain."""
    text = "\n".join(p.read_text(encoding="utf-8") for p in (home / "task-events.jsonl", home / "health.jsonl"))
    import sqlite3

    con = sqlite3.connect(home / "hibi.db")
    for row in con.execute("SELECT from_addr, to_addrs, cc_addrs, message_id FROM messages"):
        text += " " + " ".join(x or "" for x in row)
    for row in con.execute("SELECT calendar_id, ical_uid FROM calendar_events UNION ALL SELECT ical_uid, organizer FROM invites"):
        text += " " + " ".join(x or "" for x in row)
    con.close()
    addresses = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+", text)
    assert addresses and all(ALLOWED_DOMAIN.search(a) for a in addresses), [a for a in addresses if not ALLOWED_DOMAIN.search(a)]


def test_main_pages_render(client: TestClient) -> None:
    today = client.get("/ui/today")
    assert today.status_code == 200
    for expected in ("期限切れ", "今すぐ", "10日以内の期限", "周期タスクの今週の回", "長期タスク", "待ち", "新しいタスク",
                     "重複:", "［提案］", "なりすましの疑い", "AI との作業", "関連する会話（kioku）", "送れなかったメール", "組織の通知",
                     "カレンダーにまだ無い招待", "ほかに開いたタスクが"):
        assert expected in today.text, expected
    assert "終日 オープンキャンパスの準備日" in today.text  # all-day events are not shown as 00:00–00:00
    for path in ("/ui/tasks", "/ui/tasks?status=closed", "/ui/tasks?status=all", "/ui/tasks?kind=long", "/ui/tasks?kind=recurring",
                 "/ui/tasks?urgency=overdue", "/ui/tasks?source=mail", "/ui/health"):
        assert client.get(path).status_code == 200, path
    health = client.get("/ui/health").text
    assert "自動のタスクを不要にした割合" in health and "証明書の期限まで 18 日" in health


def test_snoozed_and_stalled_tasks(client: TestClient) -> None:
    today = client.get("/ui/today").text
    assert "図書館の開館時間のアンケートに答える" not in today  # snoozed until next week
    assert "図書館の開館時間のアンケートに答える" not in client.get("/ui/tasks").text
    assert "図書館の開館時間のアンケートに答える" in client.get("/ui/tasks?status=snoozed").text
    assert today.count("badge stale") == 1  # only the website rebuild has been idle for 20 days


def test_task_actions_and_kioku_corrections_work_against_the_stub(client: TestClient, home: Path) -> None:
    assert client.post("/ui/api/tasks/t-demo-0003/done", headers=CSRF).status_code == 200
    assert TaskLog(home).tasks()["t-demo-0003"].status == "done"
    key = f"{1:032x}"  # the pending item in the stub's daily digest
    assert client.post(f"/ui/api/kioku/{key}/resolved", data={"label": "x"}, headers=CSRF).status_code == 200
    assert client.post(f"/ui/api/kioku/{key}/task", data={"title": "新しい作業"}, headers=CSRF).status_code == 200
    assert any(t.title == "新しい作業" for t in TaskLog(home).tasks().values())


def test_events_are_valid_json_lines_and_relative_to_now(home: Path) -> None:
    for line in (home / "task-events.jsonl").read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        assert event["ts"] <= NOW.isoformat(timespec="seconds")  # nothing is in the future
    due = TaskLog(home).tasks()["t-demo-0003"].due
    assert due == (NOW + timedelta(days=1)).date().isoformat()
