"""場所（design.md §5.4）と、場所を使う知らせ（§9.1 の leave_soon・arrived）の試験。合成データのみ。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from hibi import attention, places, tools
from hibi.cli import main
from hibi.config import NotifyConfig
from hibi.store import Store
from hibi.web import build_app

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 3, 8, 5, tzinfo=JST)  # 木曜の朝
NO_QUIET = NotifyConfig(quiet=None)
PLACES_TOML = """
[[places]]
name = "home"
label = "自宅"

[[places]]
name = "seta"
label = "瀬田キャンパス"
match = ["瀬田", "Seta"]
match_re = ['^\\d{1,2}-\\d{3}']

[[places]]
name = "fukakusa"
label = "深草キャンパス"
match = ["深草", "Fukakusa"]

[travel]
"home>seta" = 30
"seta>home" = 30
"home>fukakusa" = 60
"fukakusa>home" = 60
"seta>fukakusa" = 60
"fukakusa>seta" = 60
"""


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / places.PLACES_FILE_NAME).write_text(PLACES_TOML, encoding="utf-8")
    return tmp_path


def _cfg(home: Path) -> places.PlacesConfig:
    return places.load_places(home)


def _event(home: Path, eid: str, summary: str, start: str, end: str, location: str | None) -> None:
    store = Store.open(home)
    store.conn.execute(
        "INSERT INTO calendar_events (calendar_id, event_id, summary, start, end, all_day, location, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
        ("main", eid, summary, start, end, 0, location, "x"),
    )
    store.conn.commit()
    store.close()


def _send(home: Path, event: str, place: str, at: datetime) -> None:
    store = Store.open(home)
    try:
        places.record(store, _cfg(home), {"event": event, "place": place, "at": at.isoformat()}, at)
    finally:
        store.close()


def test_parse_and_match(home: Path) -> None:
    cfg = _cfg(home)
    assert [p.name for p in cfg.places] == ["home", "seta", "fukakusa"] and cfg.travel_minutes("home", "seta") == 30
    assert places.match_place(cfg, "1-609").name == "seta"  # type: ignore[union-attr]
    assert places.match_place(cfg, "8-103 演習室").name == "seta"  # type: ignore[union-attr]
    assert places.match_place(cfg, "深草 22-301").name == "fukakusa"  # type: ignore[union-attr]  語が正規表現に勝つ
    assert places.match_place(cfg, None, "深草で会議").name == "fukakusa"  # type: ignore[union-attr]  欄が空なら題を語で
    assert places.match_place(cfg, "Zoom", "教授会") is None
    for bad in ({"places": [{"name": "Home"}]}, {"places": [{"name": "a"}, {"name": "a"}]},
                {"places": [{"name": "a", "match_re": ["("]}]}, {"places": [{"name": "a"}], "travel": {"a>b": 10}},
                {"places": [{"name": "a"}, {"name": "b"}], "travel": {"a>b": 0}}):
        with pytest.raises(places.PlacesError):
            places.parse_places(bad)
    assert places.load_places(home / "none") == places.PlacesConfig()


def test_record_validation_and_current(home: Path) -> None:
    cfg = _cfg(home)
    store = Store.open(home)
    try:
        for bad in (None, [], {"event": "stay", "place": "home"}, {"event": "arrive", "place": "office"},
                    {"lat": 35.0, "lon": 135.9}, {"event": "arrive", "place": "home", "at": "yesterday"},
                    {"event": "arrive", "place": "home", "at": (NOW + timedelta(minutes=10)).isoformat()},
                    {"event": "arrive", "place": "home", "at": (NOW - timedelta(days=2)).isoformat()}):
            with pytest.raises(ValueError):
                places.record(store, cfg, bad, NOW)
        assert places.current(store, cfg, NOW)["status"] == "unknown"
        # UTC で届いても、サーバーの時間帯にそろえて置く
        out = places.record(store, cfg, {"event": "arrive", "place": "home", "at": "2026-12-02T22:00:00Z"}, NOW)
        assert out["at"] == "2026-12-03T07:00:00+09:00"
        here = places.current(store, cfg, NOW)
        assert here == {"status": "at", "place": "home", "label": "自宅", "since": "2026-12-03T07:00:00+09:00"}
        assert "lat" not in json.dumps(here)
        places.record(store, cfg, {"event": "leave", "place": "home"}, NOW)
        assert places.current(store, cfg, NOW)["status"] == "moving"
        assert places.current(store, cfg, NOW + timedelta(hours=13))["status"] == "unknown"
        # 1 時間に 60 回まで
        for _ in range(places.RATE_PER_HOUR - 2):
            places.record(store, cfg, {"event": "arrive", "place": "seta"}, NOW)
        with pytest.raises(ValueError, match="多すぎ"):
            places.record(store, cfg, {"event": "arrive", "place": "seta"}, NOW)
        assert places.purge(store, NOW + timedelta(days=31)) == places.RATE_PER_HOUR
    finally:
        store.close()


def test_leave_soon_from_home_to_seta(home: Path) -> None:
    _event(home, "e1", "4年セミナー", "2026-12-03T09:00:00+09:00", "2026-12-03T10:30:00+09:00", "1-609")
    _send(home, "arrive", "home", NOW - timedelta(hours=10))
    # 出る時刻は 9:00 − 30 分 − 10 分 = 8:20。その 15 分前の 8:05 から知らせる
    assert attention.pending(home, NOW - timedelta(minutes=1), NO_QUIET) == []
    items = attention.pending(home, NOW, NO_QUIET)
    assert [i.kind for i in items] == ["leave_soon"]
    assert items[0].key == "leave:main:e1:2026-12-03T09:00:00+09:00"
    assert items[0].note == "08:20 に出る。自宅→瀬田キャンパス 30 分、09:00 開始"
    assert items[0].to_dict("count")["note"].startswith("08:20 に出る") and "title" not in items[0].to_dict("count")
    late = attention.pending(home, NOW.replace(minute=25), NO_QUIET)
    assert "（過ぎています）" in late[0].note  # type: ignore[operator]
    # 知らせたら、同じ予定の 10 分前（event_soon）は出さない
    attention.ack(home, NOW, [items[0].key], ref="slack:T:C:1.1")
    assert attention.pending(home, NOW.replace(minute=52), NO_QUIET) == []


def test_no_leave_soon_when_already_there_or_unknown(home: Path) -> None:
    _event(home, "e1", "4年セミナー", "2026-12-03T09:00:00+09:00", "2026-12-03T10:30:00+09:00", "1-609")
    _event(home, "e2", "オンライン会議", "2026-12-03T08:30:00+09:00", "2026-12-03T09:00:00+09:00", "Zoom")
    # 場所が分からなければ出る時刻は出さず、10 分前の知らせだけ
    assert [i.kind for i in attention.pending(home, NOW.replace(minute=52), NO_QUIET)] == ["event_soon"]
    _send(home, "arrive", "seta", NOW - timedelta(minutes=30))
    kinds = [i.kind for i in attention.pending(home, NOW, NO_QUIET)]
    assert "leave_soon" not in kinds  # もう瀬田にいる
    # 移動中も計算しない
    _send(home, "leave", "seta", NOW - timedelta(minutes=5))
    assert not any(i.kind == "leave_soon" for i in attention.pending(home, NOW, NO_QUIET))


def test_arrived_lists_remaining_events_there(home: Path) -> None:
    _event(home, "e1", "4年セミナー", "2026-12-03T10:45:00+09:00", "2026-12-03T12:15:00+09:00", "1-609")
    _event(home, "e2", "教授会", "2026-12-03T15:00:00+09:00", "2026-12-03T17:00:00+09:00", "深草 和顔館")
    _event(home, "e3", "林セミナー", "2026-12-03T13:30:00+09:00", "2026-12-03T15:00:00+09:00", "1-508")
    at = NOW.replace(hour=9, minute=40)
    _send(home, "arrive", "seta", at)
    items = [i for i in attention.pending(home, at + timedelta(minutes=5), NO_QUIET) if i.kind == "arrived"]
    assert len(items) == 1 and items[0].level == attention.NORMAL
    assert items[0].events == ("10:45 4年セミナー", "13:30 林セミナー")
    assert items[0].to_dict("count")["event_count"] == 2
    assert "events" not in items[0].to_dict("count")
    # 30 分を過ぎたら出さない
    assert not any(i.kind == "arrived" for i in attention.pending(home, at + timedelta(minutes=31), NO_QUIET))


def test_broken_places_does_not_stop_other_items(home: Path) -> None:
    (home / places.PLACES_FILE_NAME).write_text("[[places]]\nname = 1\n", encoding="utf-8")
    _event(home, "e1", "4年セミナー", "2026-12-03T09:00:00+09:00", "2026-12-03T10:30:00+09:00", "1-609")
    assert [i.kind for i in attention.pending(home, NOW.replace(minute=52), NO_QUIET)] == ["event_soon"]


def test_location_endpoint(home: Path) -> None:
    app = build_app(home, token="ui", allowed_users=set(), now_fn=lambda: NOW, base_path="/hibi", location_bearer="loc")
    with TestClient(app, base_url="http://testserver", follow_redirects=False) as client:
        url = "/hibi/api/location"
        ok = {"event": "arrive", "place": "seta"}
        assert client.post(url, json=ok).status_code == 401
        assert client.post(url, json=ok, headers={"authorization": "Bearer ui"}).status_code == 401
        auth = {"authorization": "Bearer loc"}
        # CSRF の目印は要らない（ショートカットからの POST）
        res = client.post(url, json=ok, headers=auth)
        assert res.status_code == 200 and res.json()["place"] == "seta"
        assert client.post(url, json={"event": "arrive", "place": "nowhere"}, headers=auth).status_code == 400
        assert client.post(url, content=b"{", headers=auth).status_code == 400
        assert client.post(url, content=b"x" * 2000, headers=auth).status_code == 413
        assert client.get(url, headers=auth).status_code in (404, 405)
    assert tools.current_place(home, NOW)["label"] == "瀬田キャンパス"  # type: ignore[index]


def test_today_and_cli(home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("HIBI_HOME", str(home))
    assert main(["location", "send", "arrive", "home"]) == 0
    assert main(["location", "send", "arrive", "office"]) == 1
    assert main(["location", "status"]) == 0
    out = capsys.readouterr().out
    assert "いまの場所：自宅（" in out
    assert tools.current_place(home / "elsewhere", NOW) is None
    token = home / "secrets" / places.LOCATION_TOKEN_SECRET
    assert main(["location", "token"]) == 0 and token.exists() and oct(token.stat().st_mode & 0o777) == "0o600"


def test_old_db_gets_location_column(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "hibi.db")
    conn.execute("CREATE TABLE calendar_events (calendar_id TEXT NOT NULL, event_id TEXT NOT NULL, status TEXT, summary TEXT, "
                 "start TEXT NOT NULL, end TEXT NOT NULL, all_day INTEGER NOT NULL DEFAULT 0, transparency TEXT, ical_uid TEXT, "
                 "hibi_id TEXT, updated TEXT, fetched_at TEXT NOT NULL, PRIMARY KEY (calendar_id, event_id))")
    conn.commit()
    conn.close()
    store = Store.open(tmp_path)
    try:
        cols = {r["name"] for r in store.conn.execute("PRAGMA table_info(calendar_events)")}
        assert "location" in cols
    finally:
        store.close()
