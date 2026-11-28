"""`hibi teams ...`：Teams の許可と接続確認（P4-0）。出力は件数だけ。"""
from __future__ import annotations

import argparse
import json
import sys

from hibi.config import hibi_home, load_config
from hibi.teams.auth import DEFAULT_PORT, TeamsAuthError, access_token, login_browser, login_device
from hibi.teams.graph import Graph, GraphError
from hibi.teams.probe import probe

EXIT_OK = 0
EXIT_ERROR = 1


def _ids():  # type: ignore[no-untyped-def]
    config = load_config(hibi_home())
    if config.teams is None:
        raise SystemExit("accounts.toml に [teams]（tenant_id・client_id）がありません")
    return config.teams.tenant_id, config.teams.client_id


def cmd_auth(args: argparse.Namespace) -> int:
    tenant, client = _ids()
    if not sys.stdin.isatty():
        print("端末から実行してください（ブラウザで許可します）", file=sys.stderr)
        return EXIT_ERROR
    try:
        if args.method == "device":
            tid = login_device(tenant, client, hibi_home())
        else:
            tid = login_browser(tenant, client, hibi_home(), port=args.port)
    except TeamsAuthError as exc:
        print(f"許可できませんでした: {exc}", file=sys.stderr)
        if args.method == "device":
            print("条件付きアクセスでデバイスコードが止められているかもしれません。--method browser も試してください", file=sys.stderr)
        return EXIT_ERROR
    print(f"許可を保存しました（~/.hibi/secrets/msal-cache、テナントが設定と{'同じ' if tid == tenant else '違う'}）")
    return EXIT_OK


def cmd_probe(args: argparse.Namespace) -> int:
    tenant, client = _ids()
    home = hibi_home()
    try:
        report = probe(Graph(lambda: access_token(tenant, client, home)))
    except (TeamsAuthError, GraphError) as exc:
        print(f"読めませんでした: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    teams = sub.add_parser("teams", help="Teams（Graph。読むだけ）")
    ts = teams.add_subparsers(dest="teams_command", required=True)
    auth = ts.add_parser("auth", help="Graph の許可を取る（User.Read・Chat.Read）")
    auth.add_argument("--method", choices=("device", "browser"), default="device")
    auth.add_argument("--port", type=int, default=DEFAULT_PORT, help="browser のときの戻り先（127.0.0.1）")
    auth.set_defaults(func=cmd_auth)
    pr = ts.add_parser("probe", help="接続確認（チャットとメッセージの件数だけ）")
    pr.set_defaults(func=cmd_probe)
