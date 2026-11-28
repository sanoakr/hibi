"""Teams（Graph）の窓口と接続確認の試験（偽の Graph、ネットワークには出ない）。"""
from __future__ import annotations

import io
import json
import urllib.error
from datetime import datetime, timezone
from typing import Any

import pytest

from hibi.config import ConfigError, parse_config
from hibi.teams.graph import GRAPH, Graph, GraphError
from hibi.teams.probe import probe

NOW = datetime(2026, 11, 22, 3, 0, tzinfo=timezone.utc)
GUID = "12345678-1234-1234-1234-1234567890ab"


def test_teams_config() -> None:
    cfg = parse_config({"teams": {"tenant_id": GUID, "client_id": GUID}})
    assert cfg.teams is not None and cfg.teams.client_id == GUID
    with pytest.raises(ConfigError):
        parse_config({"teams": {"tenant_id": "example.com", "client_id": GUID}})


class FakeGraph(Graph):
    def __init__(self, routes: dict[str, Any]) -> None:
        super().__init__(lambda: "t")
        self.routes = routes
        self.calls: list[str] = []

    def get(self, path_or_url: str) -> dict[str, Any]:
        self.calls.append(path_or_url)
        value = self.routes[path_or_url]
        if isinstance(value, Exception):
            raise value
        return value


def _msg(sender: str, created: str, mention: str | None = None, kind: str = "message") -> dict[str, Any]:
    m: dict[str, Any] = {"messageType": kind, "createdDateTime": created, "from": {"user": {"id": sender, "displayName": "山田"}},
                         "body": {"content": "秘密の本文"}}
    if mention:
        m["mentions"] = [{"mentioned": {"user": {"id": mention}}}]
    return m


def test_probe_counts_only() -> None:
    chats = [
        {"id": "c1", "chatType": "oneOnOne", "topic": "秘密の題", "lastMessagePreview": {"createdDateTime": "2026-11-21T10:00:00Z"}},
        {"id": "c2", "chatType": "group", "lastMessagePreview": {"createdDateTime": "2026-11-20T10:00:00Z"}},
        {"id": "c3", "chatType": "meeting", "lastMessagePreview": {"createdDateTime": "2026-10-01T10:00:00Z"}},
    ]
    g = FakeGraph({
        "/me?$select=id": {"id": "me"},
        "/me/chats?$expand=lastMessagePreview&$top=50": {"value": chats[:2], "@odata.nextLink": f"{GRAPH}/me/chats?page=2"},
        f"{GRAPH}/me/chats?page=2": {"value": chats[2:]},
        "/chats/c1/messages?$top=50": {"value": [_msg("you", "2026-11-21T10:00:00Z"), _msg("me", "2026-11-21T11:00:00Z"),
                                                  _msg("you", "2026-11-01T10:00:00Z"), _msg("sys", "2026-11-21T10:00:00Z", kind="systemEventMessage")]},
        "/chats/c2/messages?$top=50": GraphError(403, "forbidden"),
    })
    r = probe(g, now=NOW)
    assert r["chats"] == 3 and r["chat_types"] == {"oneOnOne": 1, "group": 1, "meeting": 1} and r["chats_active_7d"] == 2
    assert r["messages_7d"] == {"messages": 2, "from_me": 1, "in_oneOnOne": 2} and r["message_errors"] == {"403": 1}
    text = json.dumps(r, ensure_ascii=False)
    assert "秘密" not in text and "山田" not in text  # 件数だけ


def test_graph_refuses_other_hosts_and_retries_429(monkeypatch: pytest.MonkeyPatch) -> None:
    g = Graph(lambda: "t", sleep=lambda s: None)
    with pytest.raises(GraphError):
        g.get("https://evil.example/x")
    calls = {"n": 0}

    class Resp(io.BytesIO):
        def __enter__(self) -> "Resp":
            return self

        def __exit__(self, *a: Any) -> None:
            pass

    def fake_urlopen(req: Any, timeout: float) -> Resp:
        calls["n"] += 1
        assert req.get_method() == "GET" and req.headers["Authorization"] == "Bearer t"
        if calls["n"] == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "too many", {"Retry-After": "1"}, io.BytesIO(b"{}"))  # type: ignore[arg-type]
        return Resp(json.dumps({"value": [1]}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    assert g.get("/me") == {"value": [1]} and calls["n"] == 2
