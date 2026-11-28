"""`hibi calendar ...` のコマンド（段階 P0 の確認）。出力は件数だけにし、予定の件名は出さない。"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import datetime, timedelta

from hibi.calendar.gcal import CalendarError, GoogleCalendar, append_write_log, session_from_secret
from hibi.config import AppConfig, hibi_home, load_config

EXIT_OK = 0
EXIT_ERROR = 1
DEFAULT_CHECK_DAYS = 14
TEST_EVENT_MINUTES = 15
TEST_EVENT_HOUR = 9


def _load() -> tuple[AppConfig, GoogleCalendar] | None:
    home = hibi_home()
    config = load_config(home)
    if config.calendar is None:
        print("accounts.toml に [calendar] がありません", file=sys.stderr)
        return None
    return config, GoogleCalendar(session_from_secret(home))


def cmd_check(args: argparse.Namespace) -> int:
    """共有されたカレンダーが読めるかと、直近の予定の件数を確かめる。"""
    loaded = _load()
    if loaded is None:
        return EXIT_ERROR
    config, cal = loaded
    assert config.calendar is not None
    now = datetime.now().astimezone()
    status = EXIT_OK
    for calendar_id in config.calendar.read:
        try:
            entry = cal.add_to_list(calendar_id)
            events = cal.list_events(calendar_id, now, now + timedelta(days=args.days))
        except CalendarError as exc:
            print(f"- {calendar_id}: 読めません（{exc}）。サービスアカウントに共有されているか確かめてください", file=sys.stderr)
            status = EXIT_ERROR
            continue
        kinds = Counter("終日" if "date" in (e.get("start") or {}) else "時刻あり" for e in events)
        print(
            f"- {calendar_id}: 権限 {entry.get('accessRole')}、時間帯 {entry.get('timeZone')}、"
            f"今後 {args.days} 日の予定 {len(events)} 件 {dict(kinds)}"
        )
    proposal = cal.find_proposal_calendar()
    print(f"- 提案用のカレンダー: {proposal['id'] if proposal else 'まだ無い（hibi calendar setup-proposal で作る）'}")
    return status


def cmd_setup_proposal(args: argparse.Namespace) -> int:
    """提案用のカレンダーを作り（あればそのまま）、本人に共有する。"""
    loaded = _load()
    if loaded is None:
        return EXIT_ERROR
    config, cal = loaded
    assert config.calendar is not None
    existed = cal.find_proposal_calendar() is not None
    created = cal.create_proposal_calendar(config.calendar.share_with)
    if not existed:
        append_write_log(hibi_home(), {"action": "create_calendar", "calendar_id": created["id"], "share_with": config.calendar.share_with})
    print(f"{'すでにあります' if existed else '作って共有しました'}: {created['id']}")
    if not existed:
        print("共有の通知メールが届くので、開いてカレンダーの一覧に足してください")
    return EXIT_OK


def cmd_test_write(args: argparse.Namespace) -> int:
    """提案用のカレンダーに試験の予定を 1 件作り、二重に作られないことを確かめてから消す。"""
    loaded = _load()
    if loaded is None:
        return EXIT_ERROR
    _, cal = loaded
    home = hibi_home()
    proposal = cal.find_proposal_calendar()
    if proposal is None:
        print("提案用のカレンダーがありません（hibi calendar setup-proposal で作る）", file=sys.stderr)
        return EXIT_ERROR
    calendar_id = proposal["id"]
    cal.allow_write(calendar_id)
    now = datetime.now().astimezone()
    start = (now + timedelta(days=1)).replace(hour=TEST_EVENT_HOUR, minute=0, second=0, microsecond=0)
    hibi_id = f"test-{now:%Y%m%d%H%M%S}"
    event = {
        "summary": "[hibi] 書き込みの試験",
        "description": "hibi の段階 P0 の試験。すぐに消します",
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + timedelta(minutes=TEST_EVENT_MINUTES)).isoformat()},
        "transparency": "transparent",
    }
    created, made = cal.insert_event(calendar_id, event, hibi_id)
    append_write_log(home, {"action": "insert_event", "calendar_id": calendar_id, "event_id": created["id"], "hibi_id": hibi_id})
    again, made_again = cal.insert_event(calendar_id, event, hibi_id)
    cal.delete_event(calendar_id, created["id"])
    append_write_log(home, {"action": "delete_event", "calendar_id": calendar_id, "event_id": created["id"], "hibi_id": hibi_id})
    print(f"作成: {'○' if made else '×'}、同じ印での二度目は作らない: {'○' if not made_again and again['id'] == created['id'] else '×'}、削除: ○")
    return EXIT_OK if made and not made_again else EXIT_ERROR


def cmd_plan(args: argparse.Namespace) -> int:
    """作業の枠の計画を出す（既定は下見だけ。--apply で提案用のカレンダーに書く）。"""
    from hibi.planner import run
    from hibi.store import Store
    from hibi.tasks.log import TaskLog

    home = hibi_home()
    config = load_config(home)
    store = Store.open(home)
    try:
        tasks = TaskLog(home).tasks()
        now = datetime.now().astimezone()
        cal = GoogleCalendar(session_from_secret(home)) if args.apply else None
        plan_, applied, declined = run(home, store, cal, tasks, config.planner, now, dry_run=not args.apply)  # type: ignore[arg-type]
    finally:
        store.close()
    print(f"対象のタスク {plan_.eligible} 件。残す枠 {len(plan_.keep)}・足す枠 {len(plan_.add)}・消す枠 {len(plan_.remove)}")
    for label, blocks in (("足す", plan_.add), ("消す", plan_.remove)):
        for b in blocks:
            title = tasks[b.task_id].title if b.task_id in tasks else "（消えたタスク）"
            print(f"  {label}: {b.start:%m/%d %H:%M}–{b.end:%H:%M} {title}")
    if applied is not None:
        print(f"書きました: 足した {applied.added}・消した {applied.removed}・「採らない」にした {declined}")
        for err in applied.errors:
            print(f"  失敗: {err}", file=sys.stderr)
    else:
        print("（下見だけです。書くには --apply）")
    return EXIT_OK


def cmd_writes(args: argparse.Namespace) -> int:
    """カレンダーへの書き込みの記録（新しい順）。"""
    import json

    path = hibi_home() / "calendar-writes.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    undone = {r.get("undoes") for r in rows}
    for r in reversed(rows[-args.limit:]):
        mark = "（取り消し済み）" if r.get("id") in undone else ""
        print(f"{r.get('id', '-'):12} {r.get('ts', '')[5:16]} {r.get('action')} {r.get('via', '')} {mark}")
    return EXIT_OK


def cmd_undo(args: argparse.Namespace) -> int:
    from hibi.calendar.write import undo

    home = hibi_home()
    print(undo(home, GoogleCalendar(session_from_secret(home)), args.id))
    return EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """`hibi calendar` のサブコマンドを登録する。"""
    calendar = sub.add_parser("calendar", help="Google カレンダー（サービスアカウント）")
    calendar_sub = calendar.add_subparsers(dest="calendar_command", required=True)
    check = calendar_sub.add_parser("check", help="共有されたカレンダーが読めるかと、予定の件数を確かめる")
    check.add_argument("--days", type=int, default=DEFAULT_CHECK_DAYS, help="数える日数")
    check.set_defaults(func=cmd_check)
    setup = calendar_sub.add_parser("setup-proposal", help="提案用のカレンダー「hibi 提案」を作り、本人に共有する")
    setup.set_defaults(func=cmd_setup_proposal)
    test_write = calendar_sub.add_parser("test-write", help="提案用のカレンダーに試験の予定を作って消す")
    test_write.set_defaults(func=cmd_test_write)
    plan = calendar_sub.add_parser("plan", help="期限のあるタスクの作業の枠を、提案用のカレンダーに置く計画（既定は下見だけ）")
    plan.add_argument("--apply", action="store_true", help="提案用のカレンダーに書く")
    plan.set_defaults(func=cmd_plan)
    writes = calendar_sub.add_parser("writes", help="カレンダーへの書き込みの記録（新しい順）")
    writes.add_argument("--limit", type=int, default=20)
    writes.set_defaults(func=cmd_writes)
    undo_p = calendar_sub.add_parser("undo", help="本カレンダーへの書き込みを、記録の id で取り消す")
    undo_p.add_argument("id")
    undo_p.set_defaults(func=cmd_undo)
