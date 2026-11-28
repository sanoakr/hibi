"""kioku の日ごとのまとめを読む（design.md §10）。

kioku は毎晩、前日までの AI との作業を「やったこと・返事待ち・確認したい決定」にまとめる（kioku の design.md §5.7）。
hibi はそれを `GET /v1/daily` で読み、ブリーフィングと今日の画面に出す。

- トークンは秘密情報 `kioku-token`（`~/.hibi/secrets/kioku-token`）。kioku の `kioku token create hibi --scope read,correct` で発行した、
  用途を絞ったトークン（読み出しと、次の段階の訂正だけ。MCP やノートの追記には使えない）。無ければこの機能は無効
- 接続先は既定で同じマシンの kioku（`http://127.0.0.1:8830`）。環境変数 `HIBI_KIOKU_URL` で変えられる
- 届かないときはブリーフィングを止めず、欄に一言出すだけにする
- 書くのはオーナーの訂正だけ（`send_correction`、kioku の `POST /v1/corrections`、design.md §10 の例外）。対象は kioku の記述の鍵、
  操作は決まった種類で、自由に書ける文は「もう変わった」の正しい文だけ。メールの中身を kioku に送ることはない
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from hibi.secrets import SecretError, read_secret, secret_path

TOKEN_SECRET = "kioku-token"
DEFAULT_URL = "http://127.0.0.1:8830"
URL_ENV = "HIBI_KIOKU_URL"
TIMEOUT_S = 5
MAX_DAYS = 14
TEXT_MAX = 300
# 訂正の操作（kioku の corrections.ACTIONS と同じ名前）と、画面の表示
CORRECTIONS = {"resolved": "片付いた", "wrong": "違う", "proposal": "決めていない", "changed": "もう変わった",
               "confirmed": "合っている", "done": "済んだ"}
# 間違いの訂正ではなく、合っていると確かめる操作
CONFIRMATIONS = frozenset({"confirmed", "done"})
# ボタンに重ねたときの説明（今日の画面）
CORRECTION_HELP = {
    "confirmed": "記録のとおりで、まだ続いている。確認済みにして、この欄から消す",
    "done": "記録のとおりで、もう実行し終えた。確認済みにして閉じる",
    "resolved": "もう片付いた（返事した・済んだ）。この項目を閉じる",
    "wrong": "読み取りが間違っている（取り違え・事実の誤り）。この項目を閉じる",
    "proposal": "AI の提案・推奨で、自分は決めていない。この項目を閉じる",
    "changed": "そのときは決めたが、その後に変えた。正しい文を残し、古い方を閉じる",
}
CORRECTION_TEXT_MAX = 300
KEY_RE = re.compile(r"^[0-9a-f]{32}$")
# 関連する会話（GET /v1/search）。セッション id は画面のリンクに入るので形を確かめる
SEARCH_LIMIT = 3
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
ACTOR = "hibi"

# 試験で差し替える
urlopen = urllib.request.urlopen


class KiokuUnavailable(Exception):
    """kioku に届かない・応答の形が違う。"""


@dataclass(frozen=True)
class AiItem:
    theme: str
    text: str
    key: str = ""          # kioku の記述の鍵（訂正の対象を指す。次の段階で使う）
    conflict: bool = False  # kioku が「食い違いの可能性」を注記したもの


@dataclass(frozen=True)
class AiDay:
    day: date
    sessions: int
    excluded: int
    done: tuple[AiItem, ...] = field(default_factory=tuple)
    pending: tuple[AiItem, ...] = field(default_factory=tuple)
    decisions: tuple[AiItem, ...] = field(default_factory=tuple)
    backlog_open: int = 0
    backlog_days: int = 0


def enabled(home: Path) -> bool:
    return secret_path(home, TOKEN_SECRET).exists()


def _url() -> str:
    return os.environ.get(URL_ENV, DEFAULT_URL).rstrip("/")


def _clip(value: Any) -> str:
    s = str(value or "").strip()
    return s if len(s) <= TEXT_MAX else s[: TEXT_MAX - 1] + "…"


def _items(raw: Any, with_key: bool) -> tuple[AiItem, ...]:
    out = []
    for x in raw if isinstance(raw, list) else []:
        if not isinstance(x, dict) or not str(x.get("text") or "").strip():
            continue
        flags = x.get("flags") if isinstance(x.get("flags"), list) else []
        out.append(AiItem(_clip(x.get("theme")), _clip(x.get("text")), str(x.get("key") or "") if with_key else "",
                          any(str(f).startswith("conflict:") for f in flags)))
    return tuple(out)


def parse_day(raw: dict[str, Any]) -> AiDay:
    backlog = raw.get("backlog") if isinstance(raw.get("backlog"), dict) else {}
    return AiDay(
        day=date.fromisoformat(str(raw["day"])), sessions=int(raw.get("sessions") or 0), excluded=int(raw.get("excluded") or 0),
        done=_items(raw.get("done"), False), pending=_items(raw.get("pending"), True), decisions=_items(raw.get("decisions"), True),
        backlog_open=int(backlog.get("open") or 0), backlog_days=int(backlog.get("days") or 0),
    )


def fetch_days(home: Path, end: date, days: int = 1) -> list[AiDay]:
    """end から days 日遡った日のまとめ（新しい順。まとめの無い日は入らない）。"""
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days は 1〜{MAX_DAYS}")
    try:
        token = read_secret(home, TOKEN_SECRET)
    except SecretError as exc:
        raise KiokuUnavailable(str(exc)) from exc
    req = urllib.request.Request(f"{_url()}/v1/daily?{urlencode({'date': end.isoformat(), 'days': days})}",
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urlopen(req, timeout=TIMEOUT_S) as res:
            data = json.load(res)
    except urllib.error.HTTPError as exc:
        raise KiokuUnavailable(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise KiokuUnavailable(type(exc).__name__) from exc
    try:
        return [parse_day(d) for d in data["days"]]
    except (KeyError, TypeError, ValueError) as exc:
        raise KiokuUnavailable("応答の形が違う") from exc


def search_sessions(home: Path, query: str, limit: int = SEARCH_LIMIT) -> list[dict[str, str]]:
    """関連する会話を kioku の `GET /v1/search` で引く（related.py が使う）。問いはタスクの題から作った語だけ。

    返す形: [{session_id, title, one_line, started_at}]（抜粋は画面に出さないので持たない）。
    """
    try:
        token = read_secret(home, TOKEN_SECRET)
    except SecretError as exc:
        raise KiokuUnavailable(str(exc)) from exc
    req = urllib.request.Request(f"{_url()}/v1/search?{urlencode({'q': query, 'limit': limit})}",
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urlopen(req, timeout=TIMEOUT_S) as res:
            data = json.load(res)
    except urllib.error.HTTPError as exc:
        raise KiokuUnavailable(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise KiokuUnavailable(type(exc).__name__) from exc
    try:
        rows = data["sessions"]
        return [{"session_id": str(s["session_id"]), "title": _clip(s.get("title")) or "（無題）", "one_line": _clip(s.get("one_line")),
                 "started_at": str(s.get("started_at") or "")[:10]}
                for s in rows if isinstance(s, dict) and SESSION_ID_RE.match(str(s.get("session_id") or ""))]
    except (KeyError, TypeError) as exc:
        raise KiokuUnavailable("応答の形が違う") from exc


def send_correction(home: Path, key: str, action: str, text: str | None = None) -> dict[str, Any]:
    """オーナーの訂正を kioku に送る。断られた・届かないときは KiokuUnavailable（理由つき）。"""
    text = (text or "").strip()
    if not KEY_RE.match(key or "") or action not in CORRECTIONS:
        raise ValueError("対象か操作が不正")
    if (action == "changed") != bool(text) or len(text) > CORRECTION_TEXT_MAX:
        raise ValueError(f"正しい文は「もう変わった」のときだけ、{CORRECTION_TEXT_MAX} 字まで")
    try:
        token = read_secret(home, TOKEN_SECRET)
    except SecretError as exc:
        raise KiokuUnavailable(str(exc)) from exc
    payload: dict[str, str] = {"key": key, "action": action, "actor": ACTOR}
    if text:
        payload["text"] = text
    req = urllib.request.Request(f"{_url()}/v1/corrections", data=json.dumps(payload).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=TIMEOUT_S) as res:
            return json.load(res)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = str(json.load(exc).get("error") or "")
        except (ValueError, AttributeError, OSError):
            pass
        raise KiokuUnavailable(f"HTTP {exc.code}{'：' + detail if detail else ''}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise KiokuUnavailable(type(exc).__name__) from exc


def load(home: Path, today: date, days: int) -> tuple[list[AiDay], str]:
    """昨日から days 日分を読む。(まとめ, 注記)。無効なら ([], "")、届かなければ ([], 理由)。ブリーフィングは止めない。"""
    if not enabled(home):
        return [], ""
    try:
        return fetch_days(home, today - timedelta(days=1), days), ""
    except KiokuUnavailable as exc:
        return [], f"kioku に届きませんでした（{exc}）"
