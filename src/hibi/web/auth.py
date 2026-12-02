"""Web UI の認証（kioku の web/auth.py と同じ作り。design.md §9）。

ブラウザは Bearer トークンを送れないので、次の 2 つで通す。
  1. Tailscale のユーザー識別: tailscale serve が付ける `Tailscale-User-Login` ヘッダが、許可リスト（~/.hibi/ui-users）にあるユーザー。
     サーバーは 127.0.0.1 だけで待ち受けるので、ヘッダを付けられるのは tailscale serve（と、このマシンのプロセス）だけ。
  2. トークンでのログイン: UI のトークン（~/.hibi/secrets/ui-token）を入力すると、トークンから作った署名つきの Cookie を出す。
状態を変える要求（POST）には、目印のヘッダと同じオリジンを求めて CSRF を防ぐ。
"""
from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

COOKIE_NAME = "hibi_ui"
COOKIE_MAX_AGE = 30 * 24 * 3600
LOGIN_PATH = "/ui/login"
PUBLIC_PREFIXES = ("/ui/login", "/ui/static/")
LOCATION_PATH = "/api/location"  # iPhone のショートカットから場所の出入りを受ける（§5.4。location-token の Bearer）
BEARER_PREFIXES = ("/mcp", LOCATION_PATH)  # Bearer トークンで守る（UiAuth は通し、CSRF の検査も当てない）
MCP_TOKEN_SECRET = "mcp-token"
CSRF_HEADER = "x-hibi-ui"
TS_LOGIN_HEADER = "tailscale-user-login"
LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}
UI_USERS_FILE = "ui-users"
UI_TOKEN_SECRET = "ui-token"


def session_cookie(token: str) -> str:
    """トークンから作る Cookie の値。トークンそのものは Cookie に入れない。"""
    return hmac.new(token.encode(), b"hibi-ui-session-v1", hashlib.sha256).hexdigest()


def is_secure(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


def same_origin(request: Request) -> bool:
    host = request.headers.get("host", "")
    origin = request.headers.get("origin") or request.headers.get("referer")
    return bool(origin) and urlsplit(origin).netloc == host


def load_ui_users(home: Path) -> set[str]:
    path = home / UI_USERS_FILE
    if not path.exists():
        return set()
    return {line.strip().lower() for line in path.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")}


class BearerGuard:
    """決まったパス（MCP、場所の受け口）に Bearer トークンを要求する ASGI ミドルウェア。"""

    def __init__(self, app: ASGIApp, token: str, prefix: str = "/mcp") -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()
        self.prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and (scope["path"] == self.prefix or scope["path"].startswith(self.prefix + "/")):
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class StripPrefix:
    """パスの先頭の接頭辞を取り除く（tailscale serve は取り除いて届けるが、直接開いても同じように動くように）。"""

    def __init__(self, app: ASGIApp, prefix: str) -> None:
        self.app = app
        self.prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.prefix and scope["type"] in ("http", "websocket"):
            path = scope["path"]
            if path == self.prefix or path.startswith(self.prefix + "/"):
                scope = dict(scope)
                scope["path"] = path[len(self.prefix):] or "/"
                raw = scope.get("raw_path")
                if raw and raw.startswith(self.prefix.encode()):
                    scope["raw_path"] = raw[len(self.prefix):] or b"/"
        await self.app(scope, receive, send)


class UiAuth:
    """/ui への要求を、Tailscale のユーザー識別か Cookie で認証する ASGI ミドルウェア。"""

    def __init__(self, app: ASGIApp, token: str, allowed_users: set[str], base_path: str = "") -> None:
        self.app = app
        self.base = base_path
        self.cookie = session_cookie(token)
        self.allowed = {u.lower() for u in allowed_users}

    def _authenticated(self, request: Request) -> bool:
        user = request.headers.get(TS_LOGIN_HEADER, "").strip().lower()
        if user and user in self.allowed and (request.client is None or request.client.host in LOOPBACK):
            return True
        given = request.cookies.get(COOKIE_NAME, "")
        return bool(given) and hmac.compare_digest(given, self.cookie)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = request.url.path
        if path.startswith(BEARER_PREFIXES):
            await self.app(scope, receive, send)  # MCP は BearerGuard が守る（UI の CSRF の検査・ログインは当てない）
            return
        if request.method == "POST" and not path.startswith(LOGIN_PATH):
            if request.headers.get(CSRF_HEADER) != "1" or not same_origin(request):
                await JSONResponse({"error": "csrf"}, status_code=403)(scope, receive, send)
                return
        if path.startswith(PUBLIC_PREFIXES) or self._authenticated(request):
            await self.app(scope, receive, send)
            return
        if request.headers.get(CSRF_HEADER) == "1" or path.startswith("/ui/api/"):
            await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
        else:
            await RedirectResponse(f"{self.base}{LOGIN_PATH}?next={self.base}{path}", status_code=303)(scope, receive, send)
