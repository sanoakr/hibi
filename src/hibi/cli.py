"""コマンドライン（`hibi ...`）。"""
from __future__ import annotations

import argparse
import getpass
import imaplib
import json
import smtplib
import socket
import ssl
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from hibi import backup as backup_mod
from hibi import tools
from hibi import jobs
from hibi.calendar import commands as calendar_commands
from hibi.eval import commands as eval_commands
from hibi.tasks import commands as task_commands
from hibi.teams import commands as teams_commands
from hibi.calendar.gcal import CalendarError
from hibi.config import ConfigError, hibi_home, load_config
from hibi.health import STREAK_GOAL_DAYS, append_report, daily_status, notify_if_needed, read_history, run_checks, streak
from hibi.mail.imap_ro import ImapError
from hibi.mail.smtp_self import build_message, build_note, send_to_self
from hibi.probe import DEFAULT_DAYS, DEFAULT_SAMPLE, format_report, probe_account, save_report
from hibi.secrets import SecretError, write_secret

EXIT_OK = 0
EXIT_ERROR = 1


def cmd_secret_set(args: argparse.Namespace) -> int:
    """秘密情報を対話で入力して保存する（画面に出さない。引数や環境変数では受け取らない）。"""
    if not sys.stdin.isatty():
        print("端末から実行してください（パスワードは対話で入力します）", file=sys.stderr)
        return EXIT_ERROR
    first = getpass.getpass(f"{args.name} の値: ")
    second = getpass.getpass("もう一度: ")
    if first != second:
        print("一致しません。保存していません", file=sys.stderr)
        return EXIT_ERROR
    path = write_secret(hibi_home(), args.name, first)
    print(f"保存しました: {path}（権限 600）")
    return EXIT_OK


def cmd_probe(args: argparse.Namespace) -> int:
    home = hibi_home()
    config = load_config(home)
    accounts = [config.account(args.account)] if args.account else list(config.mail)
    if not accounts:
        print("accounts.toml に [[mail]] がありません", file=sys.stderr)
        return EXIT_ERROR
    status = EXIT_OK
    for acct in accounts:
        try:
            report = probe_account(acct, home, days=args.days, sample=args.sample, self_addresses=config.self_addresses)
        except (ImapError, imaplib.IMAP4.error) as exc:
            # imaplib の例外文にはサーバーの応答が入る。パスワードは入らない
            print(f"# {acct.id}: IMAP のエラー: {exc}", file=sys.stderr)
            status = EXIT_ERROR
            continue
        except (OSError, ssl.SSLError, socket.timeout) as exc:
            print(f"# {acct.id}: 接続できません: {type(exc).__name__}: {exc}", file=sys.stderr)
            status = EXIT_ERROR
            continue
        print(format_report(report))
        print(f"（集計を保存: {save_report(home, report)}）\n")
    return status


def cmd_smtp_test(args: argparse.Namespace) -> int:
    """設定の宛先に試験のメールを 1 通送る。"""
    home = hibi_home()
    config = load_config(home)
    if config.briefing is None:
        print("accounts.toml に [briefing] がありません", file=sys.stderr)
        return EXIT_ERROR
    cfg = config.briefing
    msg = build_message(
        cfg,
        subject="[hibi] SMTP の試験",
        text="hibi の段階 P0 の試験メールです。ブリーフィングと同じ経路（SMTP、自分宛て）で送っています。\n",
    )
    try:
        send_to_self(cfg, msg, home)
    except (smtplib.SMTPException, OSError) as exc:
        print(f"送れませんでした: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"送りました: {cfg.smtp_host}:{cfg.smtp_port} → 設定の宛先（Message-ID {msg['Message-ID']}）")
    return EXIT_OK


def cmd_note(args: argparse.Namespace) -> int:
    """標準入力の本文を、件名を付けて設定の宛先（自分）に送る。"""
    home = hibi_home()
    config = load_config(home)
    if config.briefing is None:
        print("accounts.toml に [briefing] がありません", file=sys.stderr)
        return EXIT_ERROR
    try:
        msg = build_note(config.briefing, args.subject, sys.stdin.read())
        send_to_self(config.briefing, msg, home)
    except ValueError as exc:
        print(f"送りませんでした: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except (smtplib.SMTPException, OSError) as exc:
        print(f"送れませんでした: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"送りました（Message-ID {msg['Message-ID']}）")
    return EXIT_OK


def backup_dest(home: Path, configured: str | None) -> Path:
    return Path(configured).expanduser() if configured else backup_mod.default_dest(home)


def cmd_backup(args: argparse.Namespace) -> int:
    """正本のバックアップ（launchd から毎日）。--list で一覧、--restore で空のディレクトリへ展開する。"""
    home = hibi_home()
    config = load_config(home)
    dest = backup_dest(home, config.backup.dest)
    if args.list:
        for path in backup_mod.list_backups(dest):
            print(f"{path.name}  {path.stat().st_size} バイト")
        return EXIT_OK
    try:
        if args.restore:
            names = backup_mod.restore(Path(args.restore).expanduser(), Path(args.to).expanduser())
            print(f"展開しました（{len(names)} ファイル）: {args.to}")
            return EXIT_OK
        result = backup_mod.run_backup(home, dest, datetime.now().astimezone(), config.backup.keep)
    except (backup_mod.BackupError, OSError) as exc:
        print(f"バックアップに失敗: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"バックアップ: {result.path}（{len(result.files)} ファイル、古い {result.pruned} 個を整理）")
    return EXIT_OK


HISTORY_DAYS = 14


def cmd_health(args: argparse.Namespace) -> int:
    """毎日の点検（launchd から）。結果を記録し、失敗や警告があれば自分宛てに知らせる。"""
    home = hibi_home()
    if args.status:
        return _print_health_status(home)
    config = load_config(home)
    report = run_checks(config, home)
    path = append_report(home, report)
    for check in report.checks:
        mark = "○" if check.ok else "×"
        print(f"{mark} {check.name}: {check.detail}" + (f"（{check.warning}）" if check.warning else ""))
    if not args.no_notify:
        try:
            if notify_if_needed(config, home, report):
                print("自分宛てに知らせました")
        except (smtplib.SMTPException, OSError) as exc:
            print(f"知らせるメールを送れませんでした: {type(exc).__name__}: {exc}", file=sys.stderr)
    print(f"記録: {path}")
    return EXIT_OK if report.ok else EXIT_ERROR


def _print_health_status(home: Path) -> int:

    by_day = daily_status(read_history(home))
    today = date.today()
    for offset in range(HISTORY_DAYS - 1, -1, -1):
        day = today - timedelta(days=offset)
        mark = ("○" if by_day[day] else "×") if day in by_day else "・"
        print(f"{day:%m-%d} {mark}")
    days = streak(by_day, today)
    print(f"連続の成功: {days} 日（目標 {STREAK_GOAL_DAYS} 日）{' 達成' if days >= STREAK_GOAL_DAYS else ''}")
    return EXIT_OK


def cmd_demo(args: argparse.Namespace) -> int:
    """Fictional demo data for the Web UI (never touches ~/.hibi)."""
    from hibi import demo

    try:
        if args.demo_command == "build":
            home = demo.build_demo_home(Path(args.dir))
            print(f"demo data written to {home} (login token: {demo.DEMO_TOKEN})")
        else:
            demo.serve_demo(Path(args.home) if args.home else None, args.port)
    except demo.DemoError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


EXIT_NOTHING = 1  # --precheck：知らせる件が無い（Orca の precheck は 0 のときだけ bot を起こす）


def cmd_attention(args: argparse.Namespace) -> int:
    """いま知らせる件（design.md §9.1）。--precheck は件数だけを出し、件があれば 0、無ければ 1 で終わる。"""
    result = tools.attention(hibi_home(), datetime.now().astimezone())
    if args.precheck:
        print(f"{result['count']} 件")
        return EXIT_OK if result["count"] else EXIT_NOTHING
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return EXIT_OK
    if result["quiet"]:
        print("静かな時間です（知らせる件は返しません）")
    for item in result["items"]:
        when = item["when"][11:16] if item.get("when") and "T" in item["when"] else ""
        print(f"[{item['label']}] {when} {item.get('title', '')}".rstrip())
        if item.get("note"):
            print(f"    {item['note']}")
    if not result["items"] and not result["quiet"]:
        print("いま知らせる件はありません")
    return EXIT_OK


def cmd_location(args: argparse.Namespace) -> int:
    """場所（design.md §5.4）。status：いまの場所、send：手で出入りを記録する（試験用）、token：ショートカット用のトークン。"""
    from hibi import places
    from hibi.store import Store

    home = hibi_home()
    now = datetime.now().astimezone()
    if args.location_command == "token":
        # 本人がショートカットに貼るために出す（画面にだけ出し、ログやノートに写さない）
        print(places.location_token(home))
        return EXIT_OK
    cfg = places.load_places(home)
    if not cfg.places:
        print(f"{home / places.PLACES_FILE_NAME} がありません（場所を使う知らせは出ません）", file=sys.stderr)
        return EXIT_NOTHING
    store = Store.open(home)
    try:
        if args.location_command == "send":
            result = places.record(store, cfg, {"event": args.event, "place": args.place}, now, via="cli")
            print(f"{result['at'][11:16]} {cfg.get(args.place).label}（{args.event}）を記録しました")  # type: ignore[union-attr]
            return EXIT_OK
        here = places.current(store, cfg, now)
    finally:
        store.close()
    if here["status"] == "unknown":
        print("いまの場所：不明（12 時間以内の知らせが無い）")
    elif here["status"] == "at":
        print(f"いまの場所：{here['label']}（{here['since'][11:16]} に着いた）")
    else:
        print(f"いまの場所：移動中（{here['since'][11:16]} に{here['label']}を出た）")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hibi", description="メール・カレンダー・kioku から日々のタスクと予定をまとめる")
    sub = parser.add_subparsers(dest="command", required=True)

    secret = sub.add_parser("secret", help="秘密情報（パスワード）の管理")
    secret_sub = secret.add_subparsers(dest="secret_command", required=True)
    secret_set = secret_sub.add_parser("set", help="対話で入力して ~/.hibi/secrets/<name> に保存する")
    secret_set.add_argument("name", help="例: imap-math（IMAP のアカウント id に imap- を付けた名前）")
    secret_set.set_defaults(func=cmd_secret_set)

    probe = sub.add_parser("probe", help="IMAP の接続確認と実態調査（読み取り専用、集計だけを出す）")
    probe.add_argument("--account", help="アカウントの id（省略するとすべて）")
    probe.add_argument("--days", type=int, default=DEFAULT_DAYS, help="通数を数える日数")
    probe.add_argument("--sample", type=int, default=DEFAULT_SAMPLE, help="ヘッダを調べる通数（新しい順）")
    probe.set_defaults(func=cmd_probe)

    smtp_test = sub.add_parser("smtp-test", help="設定の宛先（自分）に試験のメールを 1 通送る")
    smtp_test.set_defaults(func=cmd_smtp_test)

    note = sub.add_parser("note", help="標準入力の本文を、件名を付けて設定の宛先（自分）に送る（ほかの仕組みからの知らせ用）")
    note.add_argument("--subject", required=True, help="件名（先頭に [hibi] が付く）")
    note.set_defaults(func=cmd_note)

    calendar_commands.register(sub)
    jobs.register(sub)
    eval_commands.register(sub)
    task_commands.register(sub)
    teams_commands.register(sub)

    demo = sub.add_parser("demo", help="fictional demo data and a demo Web UI (does not touch ~/.hibi)")
    demo_sub = demo.add_subparsers(dest="demo_command", required=True)
    demo_build = demo_sub.add_parser("build", help="write demo data into a new or empty directory")
    demo_build.add_argument("dir")
    demo_serve = demo_sub.add_parser("serve", help="serve the Web UI with demo data on 127.0.0.1")
    demo_serve.add_argument("--port", type=int, default=8841)
    demo_serve.add_argument("--home", help="keep the demo data in this new or empty directory (default: a temporary one)")
    for p in (demo_build, demo_serve):
        p.set_defaults(func=cmd_demo)

    attention = sub.add_parser("attention", help="いま知らせる件（Orca の bot が Slack に送る。hibi 自身は送らない）")
    attention.add_argument("--json", action="store_true", help="JSON で出す")
    attention.add_argument("--precheck", action="store_true", help="件数だけを出し、件があれば 0、無ければ 1 で終わる")
    attention.set_defaults(func=cmd_attention)

    location = sub.add_parser("location", help="場所（iPhone のショートカットから届く出入り）。座標は扱わない")
    location_sub = location.add_subparsers(dest="location_command", required=True)
    location_sub.add_parser("status", help="いまの場所")
    loc_send = location_sub.add_parser("send", help="出入りを手で記録する（試験用）")
    loc_send.add_argument("event", choices=("arrive", "leave"))
    loc_send.add_argument("place", help="places.toml の name（home・seta など）")
    location_sub.add_parser("token", help="ショートカットに貼る Bearer トークンを出す（無ければ作る）")
    location.set_defaults(func=cmd_location)

    health = sub.add_parser("health", help="毎日の点検（IMAP・SMTP・カレンダー・証明書）。失敗は自分宛てに知らせる")
    health.add_argument("--status", action="store_true", help="直近の点検の結果と、連続の成功日数を出す")
    health.add_argument("--no-notify", action="store_true", help="失敗しても知らせない（手で試すとき）")
    health.set_defaults(func=cmd_health)

    backup = sub.add_parser("backup", help="正本（タスク・カレンダー書き込みの記録・設定）をバックアップする")
    backup.add_argument("--list", action="store_true", help="バックアップの一覧")
    backup.add_argument("--restore", metavar="FILE", help="バックアップを展開する（~/.hibi には直接戻さない）")
    backup.add_argument("--to", metavar="DIR", help="--restore の展開先（空のディレクトリ）")
    backup.set_defaults(func=cmd_backup)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ConfigError, SecretError) as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    except KeyError as exc:
        print(str(exc).strip("'\""), file=sys.stderr)
        return EXIT_ERROR
    except CalendarError as exc:
        print(f"カレンダーの API のエラー: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except ValueError as exc:  # 入力の誤り（場所の名前など）。places.PlacesError もここに入る
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
