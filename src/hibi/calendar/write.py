"""本カレンダーへの書き込み（design.md §8.2）。確認は二段、書き込みはすべて記録して取り消せる。

- 許すのは設定 `[calendar] write` のカレンダーだけ。サービスアカウントの権限が writer か owner でなければ書かない
- 作る：招待者・会議の URL なし、`sendUpdates=none`。`hibi_id` は `main-<内容のハッシュ>` で、同じ内容は二度作らない
- 採る（promote）：提案用のカレンダーの予定を本カレンダーに写し、提案を消す
- 変える・消す：hibi が作った予定（`hibi_id` あり）だけ
- 二段：最初の呼び出しは下見（内容・重なる予定・確認の札）だけを返し、札を付けて呼び直したときだけ書く。札は 10 分で切れる署名つきの値
- 取り消し：記録の id で、作ったものは消し、変えたものは前の値に戻し、消したものは作り直す
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets as pysecrets
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from hibi.calendar.gcal import HIBI_ID_KEY, CalendarError, GoogleCalendar, WriteNotAllowed, append_write_log
from hibi.secrets import SecretError, read_secret, write_secret

CONFIRM_KEY_SECRET = "confirm-key"
TOKEN_TTL_S = 600
MAX_EVENT_HOURS = 24
ACTIONS = ("create", "promote", "update", "delete")
WRITE_ROLES = ("writer", "owner")
LOG_FILE = "calendar-writes.jsonl"


class ConfirmError(ValueError):
    pass


def _key(home: Path) -> bytes:
    try:
        return read_secret(home, CONFIRM_KEY_SECRET).encode()
    except SecretError:
        value = pysecrets.token_hex(32)
        write_secret(home, CONFIRM_KEY_SECRET, value)
        return value.encode()


def _canonical(action: str, args: dict[str, Any]) -> str:
    return json.dumps({"action": action, "args": {k: v for k, v in sorted(args.items()) if v is not None}}, ensure_ascii=False, sort_keys=True)


def make_token(home: Path, action: str, args: dict[str, Any], now_ts: float | None = None) -> str:
    exp = int((now_ts if now_ts is not None else time.time()) + TOKEN_TTL_S)
    sig = hmac.new(_key(home), f"{exp}|{_canonical(action, args)}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_token(home: Path, action: str, args: dict[str, Any], token: str, now_ts: float | None = None) -> None:
    try:
        exp_s, sig = token.split(".", 1)
        exp = int(exp_s)
    except ValueError as exc:
        raise ConfirmError("確認の札の形が違います") from exc
    if (now_ts if now_ts is not None else time.time()) > exp:
        raise ConfirmError("確認の札の期限が切れています。下見からやり直してください")
    expected = hmac.new(_key(home), f"{exp}|{_canonical(action, args)}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise ConfirmError("確認の札が、この内容に対するものではありません。下見からやり直してください")


def _times(args: dict[str, Any], tz: Any) -> tuple[datetime, datetime]:
    try:
        s, e = datetime.fromisoformat(args["start"]), datetime.fromisoformat(args["end"])
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError("start・end は ISO 形式（2026-11-25T10:00）で指定してください") from exc
    s, e = (s if s.tzinfo else s.replace(tzinfo=tz)), (e if e.tzinfo else e.replace(tzinfo=tz))
    if e <= s or e - s > timedelta(hours=MAX_EVENT_HOURS):
        raise ValueError(f"終わりは始めより後で、{MAX_EVENT_HOURS} 時間以内にしてください")
    return s, e


def _body(args: dict[str, Any], s: datetime, e: datetime) -> dict[str, Any]:
    body: dict[str, Any] = {"summary": str(args["summary"]).strip()[:200], "start": {"dateTime": s.isoformat()}, "end": {"dateTime": e.isoformat()}}
    for key in ("location", "description"):
        if args.get(key):
            body[key] = str(args[key])[:2000]
    return body


def main_hibi_id(summary: str, s: datetime, e: datetime) -> str:
    return "main-" + hashlib.sha1(f"{summary.strip()}|{s.isoformat()}|{e.isoformat()}".encode()).hexdigest()[:16]


def validate(action: str, args: dict[str, Any], now: datetime) -> dict[str, Any]:
    """引数を確かめ、書く内容（下見）を返す。"""
    if action not in ACTIONS:
        raise ValueError(f"action は {', '.join(ACTIONS)}")
    if action in ("create", "promote"):
        if action == "create" and not str(args.get("summary") or "").strip():
            raise ValueError("summary が空です")
        if action == "promote" and not args.get("proposal_event_id"):
            raise ValueError("promote には proposal_event_id が要ります")
        if action == "create" or args.get("start"):
            s, e = _times(args, now.tzinfo)
            if s < now - timedelta(days=1):
                raise ValueError("過去の予定は作りません")
            return {"action": action, "summary": args.get("summary"), "start": s.isoformat(), "end": e.isoformat(),
                    "location": args.get("location"), "hibi_id": main_hibi_id(str(args.get("summary") or ""), s, e)}
        return {"action": action, "proposal_event_id": args["proposal_event_id"]}
    if not args.get("event_id"):
        raise ValueError(f"{action} には event_id が要ります")
    if action == "update":
        changes = {k: args[k] for k in ("summary", "start", "end", "location", "description") if args.get(k)}
        if not changes:
            raise ValueError("update には変える値が要ります")
        if ("start" in changes) != ("end" in changes):
            raise ValueError("start と end は一緒に指定してください")
        if "start" in changes:
            _times(changes, now.tzinfo)
        return {"action": action, "event_id": args["event_id"], "changes": changes}
    return {"action": action, "event_id": args["event_id"]}


def conflicts(busy: list[tuple[datetime, datetime, str]], preview: dict[str, Any]) -> list[str]:
    """下見の時間に重なる、本カレンダー側の予定（件名つき）。"""
    if not preview.get("start"):
        return []
    s, e = datetime.fromisoformat(preview["start"]), datetime.fromisoformat(preview["end"])
    return [f"{b0:%m/%d %H:%M}–{b1:%H:%M} {name}" for b0, b1, name in busy if b0 < e and s < b1]


def _log(home: Path, record: dict[str, Any]) -> str:
    append_write_log(home, record)
    return json.loads((home / LOG_FILE).read_text(encoding="utf-8").splitlines()[-1])["id"]


def execute(home: Path, cal: GoogleCalendar, main_id: str, action: str, args: dict[str, Any], now: datetime,
            proposal_id: str | None = None) -> dict[str, Any]:
    """確認の済んだ書き込みを行い、記録の id を返す。"""
    role = cal.access_role(main_id)  # type: ignore[attr-defined]
    if role not in WRITE_ROLES:
        raise WriteNotAllowed(f"本カレンダーの権限が {role or 'なし'} です。共有を「予定の変更」に上げてください")
    cal.allow_write(main_id)
    if action in ("create", "promote"):
        if action == "promote":
            if not proposal_id:
                raise ValueError("提案用のカレンダーがありません")
            src = cal.get_event(proposal_id, args["proposal_event_id"])  # type: ignore[attr-defined]
            if "dateTime" not in (src.get("start") or {}):
                raise ValueError("時刻のある提案だけ採れます")
            title = str(args.get("summary") or src.get("summary") or "").replace("［提案］", "").replace("［作業］", "").strip()
            args = {**args, "summary": title, "start": args.get("start") or src["start"]["dateTime"], "end": args.get("end") or src["end"]["dateTime"],
                    "description": args.get("description") or ""}
        s, e = _times(args, now.tzinfo)
        hibi_id = main_hibi_id(str(args["summary"]), s, e)
        created, made = cal.insert_event(main_id, _body(args, s, e), hibi_id)
        rid = _log(home, {"action": "main_create", "calendar_id": main_id, "event_id": created["id"], "hibi_id": hibi_id, "via": action,
                          "created": made}) if made else None
        if action == "promote" and made:
            proposal_hibi = (src.get("extendedProperties") or {}).get("private", {}).get(HIBI_ID_KEY)
            if proposal_hibi:
                cal.allow_write(proposal_id)  # type: ignore[arg-type]
                cal.delete_event(proposal_id, args["proposal_event_id"])  # type: ignore[arg-type]
                _log(home, {"action": "delete_event", "calendar_id": proposal_id, "event_id": args["proposal_event_id"], "hibi_id": proposal_hibi, "via": "promote"})
        return {"executed": True, "created": made, "event_id": created["id"], "undo_id": rid}
    event = cal.get_event(main_id, args["event_id"])  # type: ignore[attr-defined]
    if action == "update":
        changes = {k: args[k] for k in ("summary", "start", "end", "location", "description") if args.get(k)}
        fields: dict[str, Any] = {k: v for k, v in changes.items() if k in ("summary", "location", "description")}
        if "start" in changes:
            s, e = _times(changes, now.tzinfo)
            fields["start"], fields["end"] = {"dateTime": s.isoformat()}, {"dateTime": e.isoformat()}
        before = {k: event.get(k) for k in fields}
        cal.patch_event(main_id, args["event_id"], fields)  # type: ignore[attr-defined]
        rid = _log(home, {"action": "main_update", "calendar_id": main_id, "event_id": args["event_id"], "hibi_id": (event.get("extendedProperties") or {}).get("private", {}).get(HIBI_ID_KEY), "before": before})
        return {"executed": True, "event_id": args["event_id"], "undo_id": rid}
    # delete
    snapshot = {k: event[k] for k in ("summary", "description", "location", "start", "end", "transparency", "extendedProperties") if k in event}
    cal.delete_event(main_id, args["event_id"])
    rid = _log(home, {"action": "main_delete", "calendar_id": main_id, "event_id": args["event_id"],
                      "hibi_id": (event.get("extendedProperties") or {}).get("private", {}).get(HIBI_ID_KEY), "before": snapshot})
    return {"executed": True, "event_id": args["event_id"], "undo_id": rid}


def undo(home: Path, cal: GoogleCalendar, record_id: str) -> str:
    """記録の id の書き込みを取り消す。取り消した内容の説明を返す。"""
    path = home / LOG_FILE
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.exists() else []
    rec = next((r for r in records if r.get("id") == record_id), None)
    if rec is None:
        raise ValueError(f"記録 {record_id!r} が見つかりません")
    if any(r.get("undoes") == record_id for r in records):
        raise ValueError("すでに取り消してあります")
    action, cid = rec.get("action"), rec.get("calendar_id")
    if action not in ("main_create", "main_update", "main_delete"):
        raise ValueError("取り消せるのは、本カレンダーへの書き込み（main_create・main_update・main_delete）だけです")
    cal.allow_write(cid)
    if action == "main_create":
        cal.delete_event(cid, rec["event_id"])
        what = "作った予定を消しました"
    elif action == "main_update":
        cal.patch_event(cid, rec["event_id"], {k: v for k, v in (rec.get("before") or {}).items() if v is not None})  # type: ignore[attr-defined]
        what = "変える前の値に戻しました"
    else:
        before = dict(rec["before"])
        hibi_id = (before.get("extendedProperties") or {}).get("private", {}).get(HIBI_ID_KEY) or rec.get("hibi_id") or "restored"
        before.pop("extendedProperties", None)
        cal.insert_event(cid, before, hibi_id)
        what = "消した予定を作り直しました（予定の id は新しくなります）"
    append_write_log(home, {"action": "undo", "calendar_id": cid, "undoes": record_id, "event_id": rec.get("event_id")})
    return what
