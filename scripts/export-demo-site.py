"""Write the demo Web UI out as a static, read-only site for GitHub Pages.

Builds the same fictional data as `hibi demo` in a temporary directory, calls the app directly (no server), visits every
page and saves the HTML. Buttons, forms and logout are removed and a notice is added at the top. The real ~/.hibi is never touched.

    uv run python scripts/export-demo-site.py --out site --base /hibi
"""
from __future__ import annotations

import argparse
import html
import re
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from starlette.testclient import TestClient

from hibi import demo
from hibi.web import build_app

START = ("/ui/today", "/ui/tasks", "/ui/health")
ATTR_RE = re.compile(r'(href|src|action)="(/ui/[^"]*)"')
FORM_RE = re.compile(r"<form\b.*?</form>", re.S)
ACTIONS_RE = re.compile(r'<div class="actions"[^>]*>.*?</div>', re.S)
# 操作の畳み（⋯）とタスクを足す欄は、中身ごと外す。残ったボタン（✓・開き直す）も外す
FOLD_RE = re.compile(r'<details class="(?:more|add-task)">.*?</details>', re.S)
BUTTON_RE = re.compile(r"<button\b[^>]*>.*?</button>", re.S)
BANNER = ('<div style="background:#fff3cd;color:#664d03;padding:6px 16px;font-size:13px;text-align:center;border-bottom:1px solid #e0c97a">'
          "This is a read-only sample built from fictional data (buttons and forms do not work) / 架空のデータの読むだけの見本です。"
          ' <a href="{repo}" style="color:inherit;text-decoration:underline">GitHub</a></div>')


def _link(target: str) -> re.Pattern[str]:
    return re.compile(rf'<a\b[^>]*href="{target}"[^>]*>.*?</a>', re.S)


def _slug(url: str) -> str:
    return unquote(urlsplit(url).path).removeprefix("/ui").strip("/")


def _href(url: str, base: str) -> str:
    return f"{base}/{quote(_slug(url), safe='/-_.')}/"


def crawl(client: TestClient) -> dict[str, str]:
    pages: dict[str, str] = {}
    queue = list(START)
    while queue:
        url = queue.pop(0)
        if url in pages:
            continue
        r = client.get(url)
        if r.status_code != 200 or "/ui/login" in str(r.url):
            print(f"skip {url}: {r.status_code}", file=sys.stderr)
            continue
        pages[url] = r.text
        for _attr, link in ATTR_RE.findall(r.text):
            bare = html.unescape(link).split("#")[0]
            if bare in START and bare not in pages:  # 絞り込みの URL（クエリ付き）や、ほかのサービスのページは保存しない
                queue.append(bare)
    return pages


def rewrite(page: str, known: set[str], base: str, repo: str, kioku_url: str) -> str:
    page = FOLD_RE.sub("", page)
    page = FORM_RE.sub("", page)
    page = ACTIONS_RE.sub("", page)
    page = BUTTON_RE.sub("", page)
    page = _link("/ui/logout").sub("", page)
    page = _link("/ui/").sub(f'<a href="{kioku_url}" class="muted">kioku →</a>' if kioku_url else "", page)  # kioku の画面
    page = re.sub(r'<a\b[^>]*href="/ui/sessions/[^"]*"[^>]*>(.*?)</a>', r"\1", page, flags=re.S)  # 関連する会話（kioku のページ）は文字だけに

    def sub(m: re.Match[str]) -> str:
        attr, link = m.group(1), html.unescape(m.group(2))
        if link.startswith("/ui/static/"):
            return f'{attr}="{base}/static/{link.removeprefix("/ui/static/")}"'
        bare = link.split("#")[0]
        return f'{attr}="{_href(bare, base)}{link[len(bare):]}"' if bare in known else f'{attr}="#"'

    page = ATTR_RE.sub(sub, page)
    return re.sub(r"(<body[^>]*>)", lambda m: m.group(1) + BANNER.format(repo=repo), page, count=1)


def export(out: Path, base: str, repo: str, kioku_url: str = "") -> int:
    base = "/" + base.strip("/") if base.strip("/") else ""
    with tempfile.TemporaryDirectory() as tmp:
        home = demo.build_demo_home(Path(tmp) / "home")
        stub = demo.start_kioku_stub()
        try:
            app = build_app(home, token=demo.DEMO_TOKEN, allowed_users=set())
            with TestClient(app) as client:
                client.post("/ui/login", data={"token": demo.DEMO_TOKEN}, follow_redirects=False)
                pages = crawl(client)
        finally:
            stub.shutdown()
    known = set(pages)
    if out.exists():
        shutil.rmtree(out)
    for url, body in pages.items():
        dest = out / _slug(url) / "index.html"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(rewrite(body, known, base, repo, kioku_url), encoding="utf-8")
    static = Path(__file__).resolve().parent.parent / "src" / "hibi" / "web" / "static"
    shutil.copytree(static, out / "static")
    home_page = f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0; url={base}/today/"><a href="{base}/today/">hibi</a>\n'
    (out / "index.html").write_text(home_page, encoding="utf-8")
    shutil.copy(out / "index.html", out / "404.html")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    return len(pages)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default="site", help="where to write (removed first if it exists)")
    ap.add_argument("--base", default="/hibi", help="path prefix on the host (/<repo> for https://<user>.github.io/<repo>; empty for the root)")
    ap.add_argument("--repo", default="https://github.com/sanoakr/hibi", help="repository URL shown in the notice")
    ap.add_argument("--kioku-url", default="https://sanoakr.github.io/kioku/", help="where the 'kioku' link goes (empty removes it)")
    args = ap.parse_args()
    n = export(Path(args.out), args.base, args.repo, args.kioku_url)
    print(f"wrote {n} pages to {args.out} (base={args.base or '/'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
