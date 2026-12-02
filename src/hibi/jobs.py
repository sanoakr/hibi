"""定期ジョブのコマンド：`hibi collect`（15 分ごと）と `hibi brief`（毎朝）。design.md §12。"""
from __future__ import annotations

import argparse
import smtplib
import sys
from datetime import datetime

from hibi import kioku
from hibi.brief import build_briefing, render_html, render_text
from hibi.calendar.collect import PROPOSAL_META_KEY
from hibi.config import hibi_home, load_config
from hibi.mail.collect import MailCollector
from hibi.mail.smtp_self import build_message, send_to_self
from hibi.secrets import read_secret
from hibi.store import Store
from hibi.tasks.log import TaskLog
from hibi.tasks.recurring import generate, load_templates

EXIT_OK = 0
EXIT_ERROR = 1


def cmd_collect(args: argparse.Namespace) -> int:
    """メールとカレンダーを取り込み、期限の過ぎた本文を消す。結果は runs に記録する。"""
    home = hibi_home()
    config = load_config(home)
    store = Store.open(home)
    if args.rebuild:
        print(f"メールの写しを消しました: {store.reset_mail()} 通（取り直して仕分けし直します）")
    run_id = store.start_run("collect")
    errors: list[str] = []
    summary: list[str] = []
    try:
        mail = MailCollector(config, lambda name: read_secret(home, name), store)
        mail.run()
        errors += mail.errors
        for r in mail.results:
            if r.new or r.reset:
                cats = ",".join(f"{k}={v}" for k, v in sorted(r.categories.items()))
                summary.append(f"{r.account}/{r.folder_kind} 新 {r.new}（本文 {r.bodies}）{'［読み直し］' if r.reset else ''} {cats}")
        log = TaskLog(home)
        created = generate(log, load_templates(home), datetime.now().date())
        if created:
            summary.append(f"周期タスクの回 {created} 件")
        if not args.no_extract:
            from hibi.extract import Extractor
            from hibi.tasks.auto import auto_close, load_alert_rules

            ext = Extractor(store, log, config.self_addresses).run()
            if ext.unavailable:
                summary.append("抽出: Ollama に届かない（次の回に回す）")
            elif ext.messages:
                summary.append(f"抽出 {ext.messages} 通 → タスク {ext.tasks_created} 件")
            if ext.errors:
                summary.append(f"抽出の失敗 {len(ext.errors)} 通")
            closed = auto_close(log, store, datetime.now().astimezone(), load_alert_rules(home))
            if any(closed.values()):
                summary.append("自動で済み " + "・".join(f"{k} {v}" for k, v in closed.items() if v))
        # タスクに関連する kioku の会話（題から作った語だけで引く。届かなければ次の回に回す）
        from hibi.related import refresh as refresh_related

        rel = refresh_related(home, store, log.tasks().values(), datetime.now().astimezone())
        if rel.looked_up:
            summary.append(f"関連する会話 {rel.looked_up} 件を引いた（当たり {rel.with_hits}）")
        if rel.unavailable:
            summary.append(f"関連する会話: kioku に届かない（{rel.unavailable}）")
        bodies, headers = mail.purge()
        if bodies or headers:
            summary.append(f"消去 本文 {bodies}・ヘッダ {headers}")
        from hibi.places import purge as purge_places

        if dropped := purge_places(store, datetime.now().astimezone()):
            summary.append(f"消去 場所の出入り {dropped}")
        if config.calendar is not None:
            from hibi.calendar.collect import collect_calendars
            from hibi.calendar.gcal import GoogleCalendar, session_from_secret

            try:
                calendar_obj = GoogleCalendar(session_from_secret(home))
                cal_result = collect_calendars(config, calendar_obj, store)
                errors += [f"calendar {e}" for e in cal_result.errors]
                summary.append(f"予定 {sum(cal_result.counts.values())} 件")
                if config.planner.enabled and not cal_result.errors:
                    from hibi.planner import run as run_planner

                    planned, applied, declined = run_planner(home, store, calendar_obj, TaskLog(home).tasks(), config.planner, datetime.now().astimezone())
                    if applied and (applied.added or applied.removed or declined):
                        summary.append(f"作業の枠 +{applied.added} -{applied.removed}（採らない {declined}）")
                    if applied and applied.errors:
                        errors += [f"planner {e}" for e in applied.errors]
                if config.deadlines.enabled and not cal_result.errors:
                    from hibi.deadlines import run as run_deadlines

                    dl = run_deadlines(home, TaskLog(home).tasks(), config.deadlines, datetime.now().astimezone(), calendar_obj)
                    if dl.proposed:
                        summary.append(f"締切の提案 +{dl.proposed}")
                    errors += [f"deadlines {e}" for e in dl.errors]
            except Exception as exc:  # noqa: BLE001
                errors.append(f"calendar: {type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001 記録を残してから終える
        errors.append(f"{type(exc).__name__}: {exc}")
    detail = "; ".join(errors) if errors else ("; ".join(summary) or "新着なし")
    store.finish_run(run_id, not errors, detail)
    stamp = datetime.now().strftime("%F %T")
    print(f"{stamp} {'ok' if not errors else 'ERROR'} {detail}")
    store.close()
    return EXIT_OK if not errors else EXIT_ERROR


def cmd_brief(args: argparse.Namespace) -> int:
    """朝のブリーフィングを作って自分宛てに送る。今日すでに送っていれば何もしない（6:45 の再試行用）。"""
    home = hibi_home()
    config = load_config(home)
    store = Store.open(home)
    try:
        today = datetime.now().astimezone().date().isoformat()
        if not args.dry_run and not args.force and store.briefing_sent(today):
            print(f"今日（{today}）はもう送りました")
            return EXIT_OK
        proposal = store.get_meta(PROPOSAL_META_KEY)
        proposal_ids = {proposal} if proposal else set()
        # 前日の AI との作業（kioku の日ごとのまとめ。届かなくても止めない）
        ai_days, ai_note = kioku.load(home, datetime.now().astimezone().date(), 1)
        briefing = build_briefing(store, proposal_ids, tasks=TaskLog(home).tasks(), ai_days=ai_days, ai_note=ai_note)
        text = render_text(briefing)
        if args.dry_run:
            print(text)
            return EXIT_OK
        if config.briefing is None:
            print("accounts.toml に [briefing] がありません", file=sys.stderr)
            return EXIT_ERROR
        msg = build_message(config.briefing, subject=briefing.subject, text=text, html=render_html(briefing))
        try:
            send_to_self(config.briefing, msg, home)
        except (smtplib.SMTPException, OSError) as exc:
            print(f"送れませんでした: {type(exc).__name__}: {exc}", file=sys.stderr)
            return EXIT_ERROR
        store.mark_briefing(today, str(msg["Message-ID"]))
        print(f"送りました: {briefing.subject}（新着 {len(briefing.new_mail) + briefing.new_mail_more} 通）")
        return EXIT_OK
    finally:
        store.close()


def cmd_serve(args: argparse.Namespace) -> int:
    """Web UI を 127.0.0.1 で待ち受ける（tailnet へは tailscale serve で出す）。"""
    from hibi.web import serve

    serve(hibi_home(), port=args.port)
    return EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    serve_p = sub.add_parser("serve", help="Web UI（127.0.0.1。tailnet へは tailscale serve で出す）")
    serve_p.add_argument("--port", type=int, default=8840)
    serve_p.set_defaults(func=cmd_serve)
    collect = sub.add_parser("collect", help="メールとカレンダーを取り込む（launchd から 15 分ごと）")
    collect.add_argument("--rebuild", action="store_true", help="メールの写しを消して取り直す（仕分けの規則や自分のアドレスを変えたあと）")
    collect.add_argument("--no-extract", action="store_true", help="LLM による抽出をしない")
    collect.set_defaults(func=cmd_collect)
    brief = sub.add_parser("brief", help="朝のブリーフィングを自分宛てに送る（今日すでに送っていれば何もしない）")
    brief.add_argument("--dry-run", action="store_true", help="送らずに画面に出す")
    brief.add_argument("--force", action="store_true", help="今日すでに送っていても送る")
    brief.set_defaults(func=cmd_brief)
