"""Microsoft Graph の許可（design.md §5.3 A）。MSAL の公開クライアントで、本人として読む権限だけを取る。

- 権限は User.Read・Chat.Read（offline_access は MSAL が足す）。書く権限は付けない
- アプリの登録は本人のテナントで行う（ほかのアプリのクライアント ID は流用しない）。クライアントの秘密は持たない
- トークンのキャッシュは `~/.hibi/secrets/msal-cache`（0600）
- 許可の取り方：デバイスコード（条件付きアクセスで止められていなければ）か、認可コード＋PKCE（サーバーには SSH で入るので、
  ポートを転送して手元のブラウザで許可する）
"""
from __future__ import annotations

import threading
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from hibi.secrets import SecretError, read_secret, write_secret

CACHE_SECRET = "msal-cache"
SCOPES = ["User.Read", "Chat.Read"]
DEFAULT_PORT = 8765
AUTH_TIMEOUT_S = 600


class TeamsAuthError(Exception):
    pass


def _app(tenant_id: str, client_id: str, home: Path):  # type: ignore[no-untyped-def]
    import msal

    cache = msal.SerializableTokenCache()
    try:
        cache.deserialize(read_secret(home, CACHE_SECRET))
    except SecretError:
        pass
    app = msal.PublicClientApplication(client_id, authority=f"https://login.microsoftonline.com/{tenant_id}", token_cache=cache)
    return app, cache


def _save(cache: Any, home: Path) -> None:
    if cache.has_state_changed:
        write_secret(home, CACHE_SECRET, cache.serialize())


def _check(result: dict[str, Any] | None) -> dict[str, Any]:
    if not result or "access_token" not in result:
        detail = (result or {}).get("error_description") or (result or {}).get("error") or "トークンが得られません"
        raise TeamsAuthError(str(detail).splitlines()[0][:300])
    return result


def access_token(tenant_id: str, client_id: str, home: Path) -> str:
    """キャッシュから黙ってトークンを取る（必要なら更新する）。許可が無ければ TeamsAuthError。"""
    app, cache = _app(tenant_id, client_id, home)
    accounts = app.get_accounts()
    if not accounts:
        raise TeamsAuthError("まだ許可がありません（hibi teams auth）")
    result = app.acquire_token_silent(SCOPES, account=accounts[0])
    _save(cache, home)
    return _check(result)["access_token"]


def login_device(tenant_id: str, client_id: str, home: Path, show: Callable[[str], None] = print) -> str:
    """デバイスコードで許可する。表示された URL とコードを、手元のブラウザで入れる。"""
    app, cache = _app(tenant_id, client_id, home)
    flow = app.initiate_device_flow(scopes=SCOPES)
    if "user_code" not in flow:
        raise TeamsAuthError(str(flow.get("error_description") or flow.get("error") or "デバイスコードを始められません").splitlines()[0])
    show(flow["message"])
    result = _check(app.acquire_token_by_device_flow(flow))
    _save(cache, home)
    return str((result.get("id_token_claims") or {}).get("tid", ""))


def login_browser(tenant_id: str, client_id: str, home: Path, port: int = DEFAULT_PORT, show: Callable[[str], None] = print) -> str:
    """認可コード＋PKCE で許可する。サーバーの 127.0.0.1:<port> で戻りを受ける（手元の PC から ssh -L でつなぐ）。"""
    app, cache = _app(tenant_id, client_id, home)
    redirect = f"http://localhost:{port}"
    flow = app.initiate_auth_code_flow(SCOPES, redirect_uri=redirect)
    received: dict[str, str] = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
            if "state" in query:
                received.update(query)
                done.set()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("hibi: 受け取りました。このタブは閉じてかまいません。".encode())

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        show(f"手元の PC で `ssh -L {port}:127.0.0.1:{port} <server>` をつないだまま、次の URL をブラウザで開いてください:\n{flow['auth_uri']}")
        if not done.wait(AUTH_TIMEOUT_S):
            raise TeamsAuthError("時間内に許可が戻りませんでした")
    finally:
        server.shutdown()
    result = _check(app.acquire_token_by_auth_code_flow(flow, received))
    _save(cache, home)
    return str((result.get("id_token_claims") or {}).get("tid", ""))
