"""hibi の Web UI（design.md §9）。Starlette + Jinja2 + HTMX。127.0.0.1 で待ち受け、tailnet へは tailscale serve で出す。

画面：/ui/today（ブリーフィングと同じ中身。タスクの済み・先送り・不要・重要度をその場で変える）、/ui/tasks（絞り込み）、/ui/health。
書き込みはタスクの操作だけで、書き手は user（task-events.jsonl に追記）。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from hibi import kioku
from hibi.brief import URGENCY_COLORS, ai_day_title, build_briefing, day_label, group_tasks, relative_day
from hibi.calendar.collect import PROPOSAL_META_KEY
from hibi.health import read_history
from hibi.places import BODY_MAX_BYTES, PlacesError, load_places, location_token
from hibi.places import record as record_place
from hibi.secrets import SecretError, read_secret, write_secret
from hibi.store import Store
from hibi.tasks.commands import parse_due, task_stats
from hibi.tasks.log import TaskLog, new_task_id
from hibi.tasks.model import (
    IMPORTANCE,
    IMPORTANCE_LABELS,
    KIND_MARKS,
    KINDS,
    URGENCY_LABELS,
    URGENCY_LEVELS,
    Task,
    slack_days,
    sort_key,
    urgency,
)

from mcp.server.transport_security import TransportSecuritySettings

from . import health_view, overview
from .auth import (
    COOKIE_MAX_AGE,
    COOKIE_NAME,
    LOCATION_PATH,
    MCP_TOKEN_SECRET,
    TS_LOGIN_HEADER,
    UI_TOKEN_SECRET,
    BearerGuard,
    StripPrefix,
    UiAuth,
    is_secure,
    load_ui_users,
    session_cookie,
)

PACKAGE_DIR = Path(__file__).parent
ASSET_VERSION_LENGTH = 10


def asset_version(path: Path) -> str:
    """静的ファイルの中身の短いハッシュ。URL に付けて、中身が変わったらブラウザに取り直させる。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:ASSET_VERSION_LENGTH]
SNOOZE_CHOICES = {"1": 1, "3": 3, "7": 7}
HEALTH_DAYS = 14
# 今日の画面に出す AI との作業の日数（昨日から）
AI_DAYS = 3
STATS_DAYS = 30
# 状態を変える操作 → 記録の op と、押した後に出す文
CLOSE_OPS = {"done": ("complete", "済みにしました"), "dismiss": ("dismiss", "不要にしました"), "cancel": ("cancel", "取りやめました"),
             "reopen": ("reopen", "未着手に戻しました")}
STATUS_NOTICES = {"todo": "未着手に戻しました", "doing": "進行中にしました", "waiting": "返事待ちにしました"}
# 今日の画面の「10日以内の期限」の範囲（余裕の日数）。緊急度の「今週」（7 日）より広く、先のタスクの一部も入る
UPCOMING_DAYS = 10


def snooze_warning(task: Task, now: datetime) -> str:
    """期限を越えて隠しているときの注意。隠している間は、期限が来ても急ぎの通知が出ないため。"""
    due = task.due_at(now.tzinfo)
    if not task.is_open or not task.snoozed(now) or due is None or not task.snooze_until:
        return ""
    if due < now:
        return f"期限 {day_label(due.date())}を過ぎています。隠している間は通知も出ません"
    if due.date() < date.fromisoformat(task.snooze_until[:10]):
        return f"隠している間に期限 {day_label(due.date())}を過ぎます。その間は通知も出ません"
    return ""


def split_by_day(groups: dict[str, list[Task]], now: datetime) -> None:
    """今日の画面用に、欄を「今日・明日・10日以内」に分ける（ブリーフィングは共通の欄のまま）。

    今日 = 期限切れと「今すぐ」。明日 = 期限が明日の日付のもの。10日以内 = 残り（近い・今週）と、
    緊急度が「先」でも余裕が 10 日以内のもの（「新しいタスク」と「そのほか」から移す）。各タスクの緊急度の印は変えない。
    """
    tomorrow = (now + timedelta(days=1)).date()
    groups["today"] = list(groups.pop("urgent"))
    week = groups.pop("week")
    groups["tomorrow"] = [t for t in week if (d := t.due_at(now.tzinfo)) is not None and d.date() == tomorrow]
    upcoming = [t for t in week if t not in groups["tomorrow"]]
    for key in ("new", "other"):
        moved = [t for t in groups[key] if urgency(t, now) == "later" and (s := slack_days(t, now)) is not None and s <= UPCOMING_DAYS]
        groups[key] = [t for t in groups[key] if t not in moved]
        upcoming.extend(moved)
    groups["week"] = sorted(upcoming, key=lambda t: sort_key(t, now))


GROUP_TITLES = {
    "today": "今日（期限切れ・今すぐを含む）",
    "tomorrow": "明日",
    "week": "10日以内の期限",
    "recurring": "周期タスクの今週の回",
    "long": "長期タスク",
    "waiting": "待ち",
    "new": "新しいタスク（期限なし・先のもの）",
    "other": "そのほかの開いたタスク",
}
KIND_LABELS = {"short": "短期", "long": "長期", "recurring": "周期"}
SOURCE_KIND_LABELS = {"reply": "返信", "todo": "作業", "deadline": "締切", "meeting": "会議"}
STATUS_LABELS = {"todo": "未着手", "doing": "進行中", "waiting": "待ち", "done": "済み", "cancelled": "取りやめ", "dismissed": "不要"}


def ui_token(home: Path) -> str:
    """UI のトークン。無ければ作る（~/.hibi/secrets/ui-token、0600）。"""
    try:
        return read_secret(home, UI_TOKEN_SECRET)
    except SecretError:
        token = secrets.token_urlsafe(32)
        write_secret(home, UI_TOKEN_SECRET, token)
        return token


def mcp_token(home: Path) -> str:
    """MCP の Bearer トークン。無ければ作る（~/.hibi/secrets/mcp-token、0600）。"""
    try:
        return read_secret(home, MCP_TOKEN_SECRET)
    except SecretError:
        token = secrets.token_urlsafe(32)
        write_secret(home, MCP_TOKEN_SECRET, token)
        return token


def build_app(home: Path, token: str | None = None, allowed_users: set[str] | None = None, now_fn=None, base_path: str = "",  # type: ignore[no-untyped-def]
              mcp_server=None, mcp_bearer: str | None = None, location_bearer: str | None = None) -> Starlette:
    templates = Jinja2Templates(directory=PACKAGE_DIR / "templates")
    css_version = asset_version(PACKAGE_DIR / "static" / "style.css")  # 起動時に一度だけ計算する
    js_version = asset_version(PACKAGE_DIR / "static" / "app.js")
    # AI との作業の訂正のボタンの名前と説明（_ai_item.html）
    templates.env.globals.update(labels=kioku.CORRECTIONS, help=kioku.CORRECTION_HELP)
    token = token or ui_token(home)
    users = allowed_users if allowed_users is not None else load_ui_users(home)
    log = TaskLog(home)
    now_fn = now_fn or (lambda: datetime.now().astimezone())
    base = base_path.rstrip("/")
    cookie_path = base or "/"

    def view(task: Task, now: datetime, children: list[Task] | None = None, related: list[dict[str, str]] | None = None) -> dict[str, Any]:
        level = urgency(task, now)
        kids = children or []
        open_kids = sorted((c for c in kids if c.is_open), key=lambda c: sort_key(c, now))
        return {
            "t": task,
            "short_id": task.id[-8:],
            "urgency": level,
            "urgency_label": URGENCY_LABELS[level],
            "color": URGENCY_COLORS[level],
            "importance_label": IMPORTANCE_LABELS[task.importance],
            "kind_mark": KIND_MARKS.get(task.kind, "●"),
            "kind_label": KIND_LABELS.get(task.kind, task.kind),
            "status_label": STATUS_LABELS.get(task.status, task.status),
            "source_kind": SOURCE_KIND_LABELS.get(task.source.get("kind", ""), ""),
            "stale": task.stale(now),
            "snoozed": task.is_open and task.snoozed(now),
            "snooze_label": day_label(date.fromisoformat(task.snooze_until[:10])) if task.snooze_until else "",
            "snooze_warning": snooze_warning(task, now),
            "progress": (sum(1 for c in kids if c.status == "done"), len(kids)) if task.kind == "long" and kids else None,
            "next_step": open_kids[0].title if open_kids else None,
            "related": related or [],  # 関連する kioku の会話（related.py）
        }

    def related_of(task_id: str) -> list[dict[str, str]]:
        """1 件のタスクの関連する会話（操作のあとに行を描き直すとき）。"""
        store = Store.open(home)
        try:
            row = store.related_rows([task_id]).get(task_id)
        finally:
            store.close()
        return row["sessions"] if row else []

    def render(request: Request, name: str, status_code: int = 200, **ctx: Any) -> HTMLResponse:
        return templates.TemplateResponse(
            request, name, {"base": base, "css_version": css_version, "js_version": js_version, **ctx}, status_code=status_code
        )

    async def login(request: Request) -> Response:
        default = f"{base}/ui/today"
        nxt = request.query_params.get("next", default)
        nxt = nxt if nxt.startswith(f"{base}/ui/") and not nxt.startswith("//") else default
        if request.method == "POST":
            form = await request.form()
            given = str(form.get("token") or "").strip()
            if given and hmac.compare_digest(given.encode(), token.encode()):
                resp = RedirectResponse(nxt, status_code=303)
                resp.set_cookie(COOKIE_NAME, session_cookie(token), max_age=COOKIE_MAX_AGE, httponly=True,
                                samesite="strict", secure=is_secure(request), path=cookie_path)
                return resp
            return render(request, "login.html", status_code=401, next=nxt, failed=True)
        return render(request, "login.html", next=nxt, failed=False)

    async def logout(request: Request) -> Response:
        resp = RedirectResponse(f"{base}/ui/login", status_code=303)
        resp.delete_cookie(COOKIE_NAME, path=cookie_path)
        return resp

    async def root(request: Request) -> Response:
        return RedirectResponse(f"{base}/ui/today", status_code=303)

    async def today(request: Request) -> Response:
        now = now_fn()
        store = Store.open(home)
        try:
            proposal = store.get_meta(PROPOSAL_META_KEY)
            tasks = log.tasks()
            # AI との作業は数日分（新しい日を開き、ほかは畳む）
            ai_days, ai_note = kioku.load(home, now.date(), AI_DAYS)
            b = build_briefing(store, {proposal} if proposal else set(), now=now, tasks=tasks, ai_days=ai_days, ai_note=ai_note)
            related = {k: v["sessions"] for k, v in store.related_rows(list(tasks)).items()}
        finally:
            store.close()
        groups, children = group_tasks(tasks, now, b.since)
        split_by_day(groups, now)
        # 目立ち方を上から下へ下げる（今日 → 明日 → 10日以内 → ほか）。段は CSS の tier-N で表す
        sections = [
            (key, GROUP_TITLES[key], [view(t, now, children.get(t.id), related.get(t.id)) for t in groups[key]], tier)
            for key, tier in (("today", 1), ("tomorrow", 2), ("week", 3), ("recurring", 4), ("long", 4), ("waiting", 4), ("new", 4))
            if groups[key]
        ]
        # 今日の予定は時間軸で、明日から先は畳んだ一覧で出す
        events = [(relative_day(d, b.day) + " " + day_label(d), [e.label() for e in lines]) for d, lines in b.events.items() if d != b.day]
        tl = overview.timeline(b.events.get(b.day, []), b.day, now)
        ai = [(ai_day_title(d), d) for d in b.ai_days]
        return render(request, "today.html", b=b, sections=sections, other_count=len(groups["other"]), events=events,
                      timeline=tl, chips=overview.chips(b, sections),
                      ai=ai, now=now, user=request.headers.get(TS_LOGIN_HEADER, ""),
                      importance=IMPORTANCE, importance_labels=IMPORTANCE_LABELS)

    async def tasks_page(request: Request) -> Response:
        now = now_fn()
        q = request.query_params
        status, kind, level, source = q.get("status", "open"), q.get("kind", ""), q.get("urgency", ""), q.get("source", "")
        all_tasks = log.tasks()
        children: dict[str, list[Task]] = {}
        for t in all_tasks.values():
            if t.parent_id:
                children.setdefault(t.parent_id, []).append(t)
        rows = []
        hidden_count = 0
        for t in sorted(all_tasks.values(), key=lambda t: sort_key(t, now)):
            if status == "open" and not t.is_open:
                continue
            if status == "closed" and t.is_open:
                continue
            if status == "snoozed" and not (t.is_open and t.snoozed(now)):
                continue
            if kind and t.kind != kind:
                continue
            if level and urgency(t, now) != level:
                continue
            if source and t.source.get("type", "manual") != source:
                continue
            if status == "open" and t.snoozed(now):
                hidden_count += 1  # 今日の画面と同じく出さない。件数と、一覧へのリンクだけ出す
                continue
            rows.append(view(t, now, children.get(t.id)))
        hidden_query = urlencode({"status": "snoozed", "kind": kind, "urgency": level, "source": source})
        return render(request, "tasks.html", rows=rows, hidden_count=hidden_count, hidden_query=hidden_query, status=status, kind=kind, level=level, source=source, now=now,
                      kinds=KINDS, kind_labels=KIND_LABELS, levels=URGENCY_LEVELS, urgency_labels=URGENCY_LABELS,
                      importance=IMPORTANCE, importance_labels=IMPORTANCE_LABELS)

    async def task_op(request: Request) -> Response:
        """タスクの操作（HTMX から）。操作したタスクの行を返す。"""
        task_id, op = request.path_params["task_id"], request.path_params["op"]
        tasks = log.tasks()
        task = tasks.get(task_id)
        if task is None:
            return HTMLResponse("タスクがありません", status_code=404)
        form = await request.form()
        now = now_fn()
        notice = ""
        if op in CLOSE_OPS:
            log_op, notice = CLOSE_OPS[op]
            log.append(log_op, task_id, "user", reason="Web UI")
        elif op == "snooze":
            days = SNOOZE_CHOICES.get(str(form.get("days", "1")), 1)
            until = now.date() + timedelta(days=days)
            log.append("snooze", task_id, "user", {"until": until.isoformat()}, reason="Web UI")
            notice = f"{day_label(until)}まで隠しました"
        elif op == "unsnooze":
            log.append("snooze", task_id, "user", {"until": None}, reason="Web UI")
            notice = "隠すのをやめました"
        elif op == "importance" and form.get("value") in IMPORTANCE:
            log.append("update", task_id, "user", {"importance": form.get("value")}, reason="Web UI")
            notice = f"重要度を「{IMPORTANCE_LABELS[str(form.get('value'))]}」にしました"
        elif op == "status" and form.get("value") in ("todo", "doing", "waiting"):
            log.append("update", task_id, "user", {"status": form.get("value")}, reason="Web UI")
            notice = STATUS_NOTICES[str(form.get("value"))]
        elif op == "due":
            try:
                due = parse_due(str(form.get("value") or "").strip() or None, now.date())
            except SystemExit as exc:
                return HTMLResponse(str(exc), status_code=400)
            log.append("update", task_id, "user", {"due": due}, reason="Web UI")
            notice = "期限を変えました"
        else:
            return HTMLResponse("操作が違います", status_code=400)
        updated = log.tasks()[task_id]
        # 隠す前が「隠していない」ときだけ「元に戻す」（隠す日を変えたときは、前の日には戻らないため）
        can_undo = op == "snooze" and not task.snoozed(now)
        return render(request, "_task_row.html", r=view(updated, now, related=related_of(task_id)), notice=notice, can_undo=can_undo, now=now, importance=IMPORTANCE, importance_labels=IMPORTANCE_LABELS)

    async def task_add(request: Request) -> Response:
        form = await request.form()
        title = str(form.get("title") or "").strip()
        if not title:
            return HTMLResponse("件名が必要です", status_code=400)
        now = now_fn()
        fields: dict[str, Any] = {"title": title[:200], "kind": form.get("kind") if form.get("kind") in KINDS else "short",
                                  "importance": form.get("importance") if form.get("importance") in IMPORTANCE else "medium",
                                  "source": {"type": "manual"}}
        try:
            due = parse_due(str(form.get("due") or "").strip() or None, now.date())
        except SystemExit as exc:
            return HTMLResponse(str(exc), status_code=400)
        if due:
            fields["due"] = due
        tid = new_task_id()
        log.append("create", tid, "user", fields, reason="Web UI")
        return render(request, "_task_row.html", r=view(log.tasks()[tid], now), now=now, importance=IMPORTANCE, importance_labels=IMPORTANCE_LABELS)

    async def kioku_op(request: Request) -> Response:
        """今日の画面の AI との作業の項目への操作（HTMX から）。訂正は kioku に送り、「タスクにする」は hibi のタスクを作る。"""
        key, op = request.path_params["key"], request.path_params["op"]
        form = await request.form()
        if not kioku.KEY_RE.match(key):
            return HTMLResponse("対象が不正です", status_code=400)
        if op == "task":
            title = str(form.get("title") or "").strip()[:200]
            if not title:
                return HTMLResponse("件名が必要です", status_code=400)
            tid = new_task_id()
            log.append("create", tid, "user", {"title": title, "kind": "short", "importance": "medium",
                                               "source": {"type": "kioku", "key": key}}, reason="Web UI（AI との作業から）")
            return render(request, "_ai_done.html", message="タスクにしました", text=title)
        if op not in kioku.CORRECTIONS:
            return HTMLResponse("操作が違います", status_code=400)
        try:
            await run_in_threadpool(kioku.send_correction, home, key, op, str(form.get("text") or "") or None)
        except ValueError as exc:
            return HTMLResponse(str(exc), status_code=400)
        except kioku.KiokuUnavailable as exc:
            return HTMLResponse(f"kioku に送れませんでした（{exc}）", status_code=502)
        return render(request, "_ai_done.html", message=f"{'確認しました' if op in kioku.CONFIRMATIONS else '訂正しました'}（{kioku.CORRECTIONS[op]}）", text=str(form.get("label") or ""))

    async def health(request: Request) -> Response:
        now = now_fn()
        store = Store.open(home)
        try:
            since = (now - timedelta(hours=health_view.RUN_WINDOW_HOURS)).isoformat()
            runs = store.conn.execute("SELECT job, started_at, ok, detail FROM runs WHERE started_at >= ? ORDER BY id DESC",
                                      (since,)).fetchall()
            last_ok = store.last_success("collect")
            counts = dict(store.conn.execute("SELECT category, COUNT(*) FROM messages GROUP BY category").fetchall())
            extractions = store.conn.execute("SELECT COUNT(*), SUM(kept), SUM(error IS NOT NULL) FROM extractions").fetchone()
        finally:
            store.close()
        history = read_history(home)[-HEALTH_DAYS:]
        stats = task_stats(log.events(), (now.date() - timedelta(days=STATS_DAYS)).isoformat())
        hv = health_view.summarize(runs, last_ok, list(reversed(history)), now)
        return render(request, "health.html", hv=hv, runs=runs, counts=counts, extractions=extractions,
                      stats=stats, now=now, max_count=max(counts.values(), default=0))

    async def location(request: Request) -> Response:
        """場所の出入りを受ける（§5.4 の送り方 A）。中身の検査は places.record。座標は受けない。"""
        body = await request.body()
        if len(body) > BODY_MAX_BYTES:
            return JSONResponse({"error": "本文は 1 KB まで"}, status_code=413)
        try:
            payload = json.loads(body or b"null")
        except ValueError:
            return JSONResponse({"error": "JSON として読めません"}, status_code=400)

        def save() -> dict[str, Any]:
            cfg = load_places(home)
            store = Store.open(home)
            try:
                return record_place(store, cfg, payload, now_fn())
            finally:
                store.close()

        try:
            result = await run_in_threadpool(save)
        except PlacesError:
            return JSONResponse({"error": "places.toml が読めません（hibi の点検を見てください）"}, status_code=500)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(result)

    ui = Starlette(
        routes=[
            Route("/", root),
            Route("/login", login, methods=["GET", "POST"]),
            Route("/logout", logout),
            Route("/today", today),
            Route("/tasks", tasks_page),
            Route("/health", health),
            Route("/api/tasks", task_add, methods=["POST"]),
            Route("/api/tasks/{task_id}/{op}", task_op, methods=["POST"]),
            Route("/api/kioku/{key}/{op}", kioku_op, methods=["POST"]),
            Mount("/static", StaticFiles(directory=PACKAGE_DIR / "static"), name="static"),
        ]
    )
    if mcp_server is not None:
        # kioku と同じ作り：MCP のアプリに /ui をのせる（/mcp は Bearer、/ui は UiAuth で守る）
        app = mcp_server.streamable_http_app(
            streamable_http_path="/mcp", json_response=True, stateless_http=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        app.add_route("/", root)
        app.add_route(LOCATION_PATH, location, methods=["POST"])
        app.mount("/ui", ui)
        app.add_middleware(BearerGuard, token=mcp_bearer or mcp_token(home))
    else:
        app = Starlette(routes=[Route("/", root), Route(LOCATION_PATH, location, methods=["POST"]), Mount("/ui", ui)])
    app.add_middleware(BearerGuard, token=location_bearer or location_token(home), prefix=LOCATION_PATH)
    app.add_middleware(UiAuth, token=token, allowed_users=users, base_path=base)
    app.add_middleware(StripPrefix, prefix=base)  # 一番外側：接頭辞つきのパスも、ないパスも同じに扱う
    return app


def serve(home: Path, host: str = "127.0.0.1", port: int = 8840) -> None:
    import uvicorn

    from hibi.config import load_config
    from hibi.mcp_server import build_mcp

    base = load_config(home).ui_base_path
    app = build_app(home, base_path=base, mcp_server=build_mcp(home))
    uvicorn.run(app, host=host, port=port, log_level="info", proxy_headers=False)
