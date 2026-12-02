"""場所（design.md §5.4、段階 P6-B）。

iPhone のショートカットのオートメーション（「到着」「出発」）から、場所の出入りを受け取る（送り方 A）。
位置（緯度経度、送り方 B）はまだ受け付けない。座標は hibi の外に出さない（ここでも持たない）。

- 場所の定義と移動時間は `~/.hibi/places.toml`（秘密情報ではない。accounts.toml とは別にして、場所だけを直せるようにする）
- 予定の場所は、予定の「場所」の欄を語（match）で見て、決まらなければ正規表現（match_re）で見る。欄で決まらなければ題を語だけで見る
- いまの場所は最後の出入りから決める。出発のあとは「移動中」、最後の知らせから 12 時間を過ぎたら「不明」
"""
from __future__ import annotations

import re
import secrets
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from hibi.secrets import SecretError, read_secret, write_secret
from hibi.store import Store

PLACES_FILE_NAME = "places.toml"
LOCATION_TOKEN_SECRET = "location-token"
PLACE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
PLACE_EVENTS = ("arrive", "leave")
BODY_MAX_BYTES = 1024
FUTURE_TOLERANCE = timedelta(minutes=5)  # 時計のずれを見込んで、これより先の時刻は断る
PAST_LIMIT = timedelta(hours=24)  # 電波が無くて遅れて届いた分は受けるが、これより古いものは断る
RATE_PER_HOUR = 60
KEEP_DAYS = 30
STALE_HOURS = 12
TRAVEL_MAX_MINUTES = 600
LABEL_MAX_CHARS = 40
MATCH_MAX_ITEMS = 20


class PlacesError(ValueError):
    """places.toml の誤り。"""


@dataclass(frozen=True)
class Place:
    name: str
    label: str
    match: tuple[str, ...] = ()
    match_re: tuple[re.Pattern[str], ...] = ()


@dataclass(frozen=True)
class PlacesConfig:
    places: tuple[Place, ...] = ()
    travel: dict[tuple[str, str], int] = field(default_factory=dict)

    def get(self, name: str) -> Place | None:
        return next((p for p in self.places if p.name == name), None)

    def travel_minutes(self, origin: str, dest: str) -> int | None:
        return self.travel.get((origin, dest))


def parse_places(data: dict[str, Any]) -> PlacesConfig:
    """places.toml の中身を読む。`[[places]]` と `[travel]`（"home>seta" = 30）。"""
    places: list[Place] = []
    for i, table in enumerate(data.get("places", [])):
        where = f"[[places]] {i + 1} 番目"
        if not isinstance(table, dict):
            raise PlacesError(f"{where} は表にしてください")
        name = table.get("name")
        if not isinstance(name, str) or not PLACE_NAME_RE.match(name):
            raise PlacesError(f"{where}: `name` は英小文字で始まる 32 字までの名前（home、seta など）")
        if any(p.name == name for p in places):
            raise PlacesError(f"{where}: `name` = {name!r} が重なっています")
        label = table.get("label", name)
        if not isinstance(label, str) or not label or len(label) > LABEL_MAX_CHARS:
            raise PlacesError(f"{where}: `label` は {LABEL_MAX_CHARS} 字までの文字列")
        words = table.get("match", [])
        patterns = table.get("match_re", [])
        for key, values in (("match", words), ("match_re", patterns)):
            if not isinstance(values, list) or len(values) > MATCH_MAX_ITEMS or not all(isinstance(v, str) and v for v in values):
                raise PlacesError(f"{where}: `{key}` は空でない文字列の配列（{MATCH_MAX_ITEMS} 個まで）")
        try:
            compiled = tuple(re.compile(p) for p in patterns)
        except re.error as exc:
            raise PlacesError(f"{where}: `match_re` の正規表現が読めません: {exc}") from exc
        places.append(Place(name=name, label=label, match=tuple(words), match_re=compiled))
    names = {p.name for p in places}
    travel: dict[tuple[str, str], int] = {}
    for key, minutes in (data.get("travel") or {}).items():
        origin, sep, dest = key.partition(">")
        if not sep or origin not in names or dest not in names or origin == dest:
            raise PlacesError(f"[travel]: {key!r} は \"出る場所>行く場所\" の形で、[[places]] の名前を使ってください")
        if not isinstance(minutes, int) or isinstance(minutes, bool) or not 1 <= minutes <= TRAVEL_MAX_MINUTES:
            raise PlacesError(f"[travel]: {key!r} は 1〜{TRAVEL_MAX_MINUTES} 分の整数")
        travel[(origin, dest)] = minutes
    return PlacesConfig(places=tuple(places), travel=travel)


def load_places(home: Path) -> PlacesConfig:
    """`<home>/places.toml` を読む。無ければ場所なし（場所を使う知らせは出ない）。"""
    path = home / PLACES_FILE_NAME
    if not path.exists():
        return PlacesConfig()
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise PlacesError(f"{path}: TOML として読めません: {exc}") from exc
    return parse_places(data)


def match_place(cfg: PlacesConfig, location: str | None, title: str | None = None) -> Place | None:
    """予定の場所。場所の欄を語 → 正規表現の順に見て、決まらなければ題を語だけで見る。"""
    loc = (location or "").strip()
    if loc:
        for p in cfg.places:
            if any(w in loc for w in p.match):
                return p
        for p in cfg.places:
            if any(r.search(loc) for r in p.match_re):
                return p
    text = title or ""
    for p in cfg.places:
        if any(w in text for w in p.match):
            return p
    return None


# ---------------------------------------------------------------- 受け取り


def location_token(home: Path) -> str:
    """ショートカットが送る Bearer トークン。無ければ作る（~/.hibi/secrets/location-token、0600）。UI・MCP とは別。"""
    try:
        return read_secret(home, LOCATION_TOKEN_SECRET)
    except SecretError:
        token = secrets.token_urlsafe(32)
        write_secret(home, LOCATION_TOKEN_SECRET, token)
        return token


def record(store: Store, cfg: PlacesConfig, payload: Any, now: datetime, via: str = "shortcut") -> dict[str, Any]:
    """場所の出入りを 1 件記録する。おかしな中身は ValueError で断る（理由は送り手に返してよい短い文）。"""
    if not isinstance(payload, dict):
        raise ValueError("JSON のオブジェクトを送ってください")
    if "lat" in payload or "lon" in payload:
        raise ValueError("位置（緯度経度）はまだ受け付けていません。場所の出入り（event と place）を送ってください")
    event, place, at_value = payload.get("event"), payload.get("place"), payload.get("at")
    if event not in PLACE_EVENTS:
        raise ValueError("event は arrive か leave")
    if not isinstance(place, str) or cfg.get(place) is None:
        raise ValueError("place が places.toml に無い名前です")
    at = now
    if at_value is not None:
        try:
            at = datetime.fromisoformat(str(at_value).strip())
        except ValueError as exc:
            raise ValueError("at は ISO 8601 の時刻（2026-12-03T08:10:00+09:00 など）") from exc
        # 表の時刻は文字列で比べるので、サーバーの時間帯にそろえる（Z で届いても +09:00 で置く）
        at = at.replace(tzinfo=now.tzinfo) if at.tzinfo is None else at.astimezone(now.tzinfo)
        if at > now + FUTURE_TOLERANCE:
            raise ValueError("at が未来です")
        if at < now - PAST_LIMIT:
            raise ValueError("at が古すぎます（24 時間より前）")
    recent = store.conn.execute("SELECT COUNT(*) FROM place_events WHERE received_at > ?",
                                ((now - timedelta(hours=1)).isoformat(),)).fetchone()[0]
    if recent >= RATE_PER_HOUR:
        raise ValueError("送る回数が多すぎます（1 時間に 60 回まで）")
    store.conn.execute("INSERT INTO place_events (at, place, event, via, received_at) VALUES (?,?,?,?,?)",
                       (at.isoformat(timespec="seconds"), place, event, via, now.isoformat(timespec="seconds")))
    store.conn.commit()
    return {"ok": True, "place": place, "event": event, "at": at.isoformat(timespec="seconds")}


def purge(store: Store, now: datetime) -> int:
    cur = store.conn.execute("DELETE FROM place_events WHERE at < ?", ((now - timedelta(days=KEEP_DAYS)).isoformat(),))
    store.conn.commit()
    return cur.rowcount


# ---------------------------------------------------------------- いまの場所


def current(store: Store, cfg: PlacesConfig, now: datetime) -> dict[str, Any]:
    """いまの場所。status は at（いる）・moving（出発のあと）・unknown（知らせが無いか古い）。座標は返さない。"""
    row = store.conn.execute("SELECT at, place, event FROM place_events WHERE at <= ? ORDER BY at DESC, id DESC LIMIT 1",
                             (now.isoformat(),)).fetchone()
    if row is None:
        return {"status": "unknown", "place": None, "label": None, "since": None}
    since = datetime.fromisoformat(row["at"])
    place = cfg.get(row["place"])
    label = place.label if place else row["place"]
    if now - since > timedelta(hours=STALE_HOURS):
        return {"status": "unknown", "place": None, "label": None, "since": None, "last": {"label": label, "at": row["at"]}}
    status = "at" if row["event"] == "arrive" else "moving"
    return {"status": status, "place": row["place"], "label": label, "since": row["at"]}


def arrivals_since(store: Store, since: datetime, now: datetime) -> list[dict[str, Any]]:
    """この間の「到着」（新しい順でなく古い順）。"""
    rows = store.conn.execute("SELECT at, place FROM place_events WHERE event = 'arrive' AND at > ? AND at <= ? ORDER BY at, id",
                              (since.isoformat(), now.isoformat())).fetchall()
    return [{"at": r["at"], "place": r["place"]} for r in rows]
