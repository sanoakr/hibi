"""正解の確認（design.md §7.3）。判定役の正解のうち、モデルが逃したものを本人が確かめるためのファイルを作り、印を読み込む。

ファイルは `~/.hibi/eval/<セット>/review.md`（0600）。本文の抜粋を含むので、会話には出さない。
本人は各項目の「- [ ] タスクではない」に x を付ける（`- [x]`）。読み込むと、その正解を除いて集計し直せる。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

REVIEW_FILE = "review.md"
EXCERPT_CHARS = 400
_ENTRY_RE = re.compile(r"^### (e\d{3})-g(\d+)\b.*?^- \[( |x|X)\] タスクではない", re.MULTILINE | re.DOTALL)


def _hits(j: dict[str, Any]) -> dict[str, set[int]]:
    hits: dict[str, set[int]] = {}
    for side in ("X", "Y"):
        hits[j[side]] = {
            e.get("gold") for e in (j.get("labels") or {}).get(side, []) if e.get("label") in ("match", "due_error") and e.get("gold") is not None
        }
    return hits


def write_review(path: Path, items: list[dict[str, Any]], judgments: list[dict[str, Any]]) -> int:
    """少なくとも片方が逃した正解を書き出す。書いた項目の数を返す。"""
    by_id = {it["eval_id"]: it for it in items}
    groups: dict[str, list[str]] = {"両方が逃した": [], "片方だけが逃した": []}
    for j in sorted(judgments, key=lambda r: r["eval_id"]):
        if "error" in j:
            continue
        item = by_id[j["eval_id"]]
        hits = _hits(j)
        models = sorted(hits)
        for gi, g in enumerate(j.get("gold") or []):
            got = [m for m in models if gi in hits[m]]
            if len(got) == len(models):
                continue
            missed_by = [m for m in models if m not in got]
            excerpt = item["body"].replace("\n", " ")[:EXCERPT_CHARS]
            entry = "\n".join(
                [
                    f"### {j['eval_id']}-g{gi}（{item['category']}、宛先 {item['position']}）",
                    f"- 件名: {item['subject']}",
                    f"- 差出人: {item['from_name']} <{item['from_addr']}>",
                    f"- 正解: [{g.get('kind')}] {g.get('title')}" + (f"（期限 {g.get('due')}）" if g.get("due") else ""),
                    f"- 根拠: {g.get('quote', '')}",
                    f"- 逃したモデル: {', '.join(missed_by)}",
                    f"- 本文の冒頭: {excerpt}",
                    "- [ ] タスクではない",
                    "",
                ]
            )
            groups["両方が逃した" if not got else "片方だけが逃した"].append(entry)
    header = [
        "# 正解の確認",
        "",
        "判定役（claude-opus-5-5）が作った正解のうち、モデルが逃したものです。",
        "本人のタスクと言えないもの（お知らせだけ、自分は対象外、もう済んでいる等）は `- [ ]` を `- [x]` にしてください。",
        "保存したら `uv run hibi eval report --set <セット>` で、印を付けた正解を除いた数字も出ます。",
        "",
    ]
    body: list[str] = []
    for title, entries in groups.items():
        body.append(f"## {title}（{len(entries)} 件）\n")
        body.extend(entries)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(header + body))
    return sum(len(v) for v in groups.values())


def read_rejected(path: Path) -> set[tuple[str, int]]:
    """「タスクではない」に印の付いた正解（評価の id, 正解の番号）。"""
    if not path.exists():
        return set()
    return {(m.group(1), int(m.group(2))) for m in _ENTRY_RE.finditer(path.read_text(encoding="utf-8")) if m.group(3).lower() == "x"}
