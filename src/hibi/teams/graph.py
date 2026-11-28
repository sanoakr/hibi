"""Microsoft Graph の読み取りの窓口（GET だけ）。"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any

GRAPH = "https://graph.microsoft.com/v1.0"
TIMEOUT_S = 60
MAX_RETRIES = 3
DEFAULT_RETRY_AFTER_S = 10


class GraphError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status}: {message}")
        self.status = status


class Graph:
    """GET だけを出す（書く命令のメソッドは持たない）。429・503 は Retry-After に従って待つ。"""

    def __init__(self, token: Callable[[], str], sleep: Callable[[float], None] = time.sleep) -> None:
        self._token = token
        self._sleep = sleep

    def get(self, path_or_url: str) -> dict[str, Any]:
        url = path_or_url if path_or_url.startswith("https://") else f"{GRAPH}{path_or_url}"
        if not url.startswith(GRAPH):
            raise GraphError(0, "Graph の外の URL には出しません")
        for attempt in range(MAX_RETRIES + 1):
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._token()}", "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT_S) as res:
                    return json.load(res)
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 503) and attempt < MAX_RETRIES:
                    self._sleep(float(exc.headers.get("Retry-After") or DEFAULT_RETRY_AFTER_S))
                    continue
                try:
                    message = json.loads(exc.read().decode()).get("error", {}).get("message", "")
                except (ValueError, AttributeError):
                    message = ""
                raise GraphError(exc.code, message[:300]) from exc
        raise GraphError(429, "待っても制限が解けません")

    def pages(self, path: str, limit: int | None = None) -> Iterator[dict[str, Any]]:
        """`@odata.nextLink` をたどる。"""
        url: str | None = path
        count = 0
        while url:
            page = self.get(url)
            for item in page.get("value", []):
                yield item
                count += 1
                if limit is not None and count >= limit:
                    return
            url = page.get("@odata.nextLink")
