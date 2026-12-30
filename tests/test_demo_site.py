"""The static demo site export (scripts/export-demo-site.py)."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from urllib.parse import unquote

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "export-demo-site.py"
FICTIONAL = ("example.com", "example.org", "example.net")


def _load():  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location("export_demo_site", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_exported_site_is_read_only_and_links_resolve(tmp_path: Path) -> None:
    out = tmp_path / "site"
    n = _load().export(out, "/hibi", "https://example.com/repo", "https://example.com/kioku/")
    assert n == 3 and (out / "index.html").exists() and (out / "static" / "style.css").exists() and (out / ".nojekyll").exists()
    for page in ("today", "tasks", "health"):
        text = (out / page / "index.html").read_text(encoding="utf-8")
        assert "/ui/" not in text and "<form" not in text and "<button" not in text and "hx-post" not in text, page
        assert "read-only sample" in text and 'href="https://example.com/kioku/"' in text
        for link in re.findall(r'(?:href|src)="(/hibi/[^"]*)"', text):
            rel = unquote(link.removeprefix("/hibi/").split("#")[0].split("?")[0])  # ?v= は取り直しのための版
            target = out / rel if rel.endswith((".css", ".js", ".svg")) else out / rel / "index.html"
            assert target.exists(), (page, link)


def test_exported_site_has_only_fictional_addresses(tmp_path: Path) -> None:
    out = tmp_path / "site"
    _load().export(out, "", "https://example.com/repo")
    found = 0
    for f in out.rglob("*.html"):
        text = re.sub(r"<script\b[^>]*></script>", "", f.read_text(encoding="utf-8"))  # CDN の htmx.org@2.0.4 はアドレスではない
        for addr in re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", text):
            found += 1
            assert addr.endswith(FICTIONAL), (f, addr)
    assert found > 0  # the scan must see the demo's addresses, or it proves nothing
