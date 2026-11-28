"""抽出の実行・機械の検査・判定・集計（design.md §7.3 ②〜⑤）。どの段も途中から続けられる。"""
from __future__ import annotations

import json
import os
import random
import re
import statistics
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hibi.eval.evalset import read_jsonl
from hibi.eval.prompts import (
    EXTRACT_VERSION,
    PROMPTS,
    output_key,
    GOLD_SYSTEM,
    MATCH_SYSTEM,
    actionable,
    extract_user,
    gold_user,
    match_user,
)
from hibi.llm import CallError, ChatClient, call, parse_json

# 判定の並びを決める乱数の種（評価セットの id と組み合わせる）
JUDGE_SEED = 7
FP_LABELS = ("false_positive", "assignee_error", "duplicate")
HIT_LABELS = ("match", "due_error")
# 決め方（design.md §7.3）：誤検出率の差が 10 ポイント以内、拾えた割合が 85% 以上
FP_MARGIN = 0.10
RECALL_RATIO = 0.85
_WS_RE = re.compile(r"\s+")


def _append(path: Path, row: dict[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with open(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _done(path: Path) -> set[str]:
    """済んだ評価の id（エラーで終わったものは含めず、次の実行で取り直す。同じ id は後の行が勝つ）。"""
    last: dict[str, dict[str, Any]] = {}
    for row in read_jsonl(path):
        last[row["eval_id"]] = row
    return {eid for eid, row in last.items() if "error" not in row}


def extract_all(
    items: list[dict[str, Any]],
    client: ChatClient,
    out: Path,
    self_addresses: list[str],
    limit: int | None = None,
    progress: Callable[[str], None] = lambda s: None,
    version: str = EXTRACT_VERSION,
) -> int:
    """抽出を実行して `out` に追記する。済んだものは飛ばす。実行した件数を返す。"""
    system = PROMPTS[version]
    done = _done(out)
    count = 0
    for item in items:
        if item["eval_id"] in done:
            continue
        if limit is not None and count >= limit:
            break
        row: dict[str, Any] = {"eval_id": item["eval_id"], "model": client.name, "version": version}
        try:
            reply = call(client, system, extract_user(item, self_addresses))
            row["stats"] = reply.stats()
            row["raw"] = reply.content
            try:
                parsed = parse_json(reply.content)
                row["items"] = parsed.get("items", []) if isinstance(parsed, dict) else None
            except ValueError:
                row["items"] = None
        except CallError as exc:
            row["error"] = str(exc)
            row["items"] = None
        _append(out, row)
        count += 1
        progress(f"{item['eval_id']} {'ok' if row.get('items') is not None else 'NG'}")
    return count


def quote_found(quote: str, item: dict[str, Any]) -> bool:
    """引用が本文（とスレッドの直前のメール）に逐語であるか。空白の違いは無視する。"""
    needle = _WS_RE.sub("", quote or "")
    if len(needle) < 4:
        return False
    hay = _WS_RE.sub("", item["body"] + "".join(c["body"] for c in item.get("context") or []))
    return needle in hay


def judge_all(
    items: list[dict[str, Any]],
    outputs: dict[str, dict[str, dict[str, Any]]],
    judge: ChatClient,
    out: Path,
    self_addresses: list[str],
    set_id: str,
    limit: int | None = None,
    progress: Callable[[str], None] = lambda s: None,
    gold_cache: dict[str, list[dict[str, Any]]] | None = None,
) -> int:
    """正解を作り（抽出結果を見せずに）、そのあと 2 つの抽出結果を伏せて判定する。正解が `gold_cache` にあれば作り直さない。"""
    gold_cache = gold_cache or {}
    models = sorted(outputs)
    if len(models) != 2:
        raise ValueError(f"比べる抽出結果は 2 つ必要です（いま {models}）")
    done = _done(out)
    count = 0
    for item in items:
        eid = item["eval_id"]
        if eid in done or any(eid not in outputs[m] for m in models):
            continue
        if limit is not None and count >= limit:
            break
        rng = random.Random(f"{set_id}:{eid}:{JUDGE_SEED}")
        order = models[:] if rng.random() < 0.5 else models[::-1]
        row: dict[str, Any] = {"eval_id": eid, "judge": judge.name, "X": order[0], "Y": order[1]}
        try:
            if eid in gold_cache:
                gold = gold_cache[eid]
            else:
                gold = parse_json(call(judge, GOLD_SYSTEM, gold_user(item, self_addresses)).content).get("gold", [])
            x = actionable(outputs[order[0]][eid].get("items") or [])
            y = actionable(outputs[order[1]][eid].get("items") or [])
            row["gold"] = gold
            if x or y:
                match_reply = call(judge, MATCH_SYSTEM, match_user(item, self_addresses, gold, x, y))
                labels = parse_json(match_reply.content)
                row["labels"] = {"X": labels.get("X", []), "Y": labels.get("Y", [])}
                row["notes"] = labels.get("notes", "")
            else:
                row["labels"] = {"X": [], "Y": []}
        except (CallError, ValueError, AttributeError) as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"
        _append(out, row)
        count += 1
        progress(f"{eid} {'ok' if 'error' not in row else 'NG'}")
    return count


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 3) if den else None


def report(
    items: list[dict[str, Any]],
    outputs: dict[str, dict[str, dict[str, Any]]],
    judgments: list[dict[str, Any]],
    rejected: set[tuple[str, int]] | None = None,
) -> dict[str, Any]:
    """集計（件数と割合だけ。本文・件名は入れない）。`rejected` は本人が「タスクではない」とした正解で、正解からも当たりからも除く。"""
    rejected = rejected or set()
    by_id = {it["eval_id"]: it for it in items}
    ids = set(by_id)
    outputs = {m: {eid: r for eid, r in rows.items() if eid in ids} for m, rows in outputs.items()}
    result: dict[str, Any] = {"items": len(items), "judged": 0, "models": {}}
    valid = [j for j in judgments if "error" not in j and j["eval_id"] in ids]
    result["judged"] = len(valid)
    result["judge_errors"] = sum(1 for j in judgments if "error" in j and j["eval_id"] in ids)
    gold_total = sum(1 for j in valid for gi, _ in enumerate(j.get("gold") or []) if (j["eval_id"], gi) not in rejected)
    result["gold_items"] = gold_total
    result["gold_rejected"] = sum(1 for j in valid for gi, _ in enumerate(j.get("gold") or []) if (j["eval_id"], gi) in rejected)
    for model, rows in outputs.items():
        seconds = [r["stats"]["seconds"] for r in rows.values() if r.get("stats")]
        acts = [(eid, it) for eid, r in rows.items() for it in actionable(r.get("items") or [])]
        labels: Counter[str] = Counter()
        hit_gold = 0
        for j in valid:
            if model not in (j["X"], j["Y"]):
                continue
            side = "X" if j["X"] == model else "Y"
            entries = (j.get("labels") or {}).get(side, [])
            for e in entries:
                label = e.get("label", "?")
                # 本人が「タスクではない」とした正解に当たった項目は、誤検出として数え直す
                if label in HIT_LABELS and (j["eval_id"], e.get("gold")) in rejected:
                    label = "false_positive"
                labels[label] += 1
            hit_gold += len({
                e.get("gold") for e in entries
                if e.get("label") in HIT_LABELS and e.get("gold") is not None and (j["eval_id"], e.get("gold")) not in rejected
            })
        judged_items = sum(labels.values())
        hits = sum(labels[k] for k in HIT_LABELS)
        result["models"][model] = {
            "outputs": len(rows),
            "json_ok": _rate(sum(1 for r in rows.values() if r.get("items") is not None), len(rows)),
            "actionable_items": len(acts),
            "quote_found": _rate(sum(1 for eid, it in acts if quote_found(it.get("quote", ""), by_id[eid])), len(acts)),
            "seconds_median": round(statistics.median(seconds), 2) if seconds else None,
            "seconds_mean": round(statistics.mean(seconds), 2) if seconds else None,
            "labels": dict(labels),
            "fp_rate": _rate(sum(labels[k] for k in FP_LABELS), judged_items),
            "assignee_error_rate": _rate(labels["assignee_error"], judged_items),
            "due_error_rate": _rate(labels["due_error"], hits),
            "recall_vs_gold": _rate(hit_gold, gold_total),
            "valid_extra": labels["valid_extra"],
        }
    result["decision"] = decide(result["models"])
    return result


def decide(models: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """design.md §7.3 の決め方。ローカル（qwen）と Claude の 2 つがそろっているときだけ判断する。"""
    local = next((m for m in models if not m.startswith("claude")), None)
    claude = next((m for m in models if m.startswith("claude")), None)
    if local is None or claude is None:
        return {"ready": False}
    lm, cm = models[local], models[claude]
    if lm["fp_rate"] is None or cm["fp_rate"] is None or not cm["recall_vs_gold"] or lm["recall_vs_gold"] is None:
        return {"ready": False}
    fp_ok = lm["fp_rate"] - cm["fp_rate"] <= FP_MARGIN
    recall_ok = lm["recall_vs_gold"] >= RECALL_RATIO * cm["recall_vs_gold"]
    return {
        "ready": True,
        "fp_gap": round(lm["fp_rate"] - cm["fp_rate"], 3),
        "recall_ratio": round(lm["recall_vs_gold"] / cm["recall_vs_gold"], 3),
        "fp_ok": fp_ok,
        "recall_ok": recall_ok,
        "local_only": fp_ok and recall_ok,
    }


def load_outputs(set_dir: Path) -> dict[str, dict[str, dict[str, Any]]]:
    outputs: dict[str, dict[str, dict[str, Any]]] = {}
    for path in sorted(set_dir.glob("extract-*.jsonl")):
        rows = read_jsonl(path)
        if rows:
            key = output_key(rows[0]["model"], rows[0].get("version", EXTRACT_VERSION))
            outputs[key] = {r["eval_id"]: r for r in rows}
    return outputs


def gold_from(judgments: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """これまでの判定から正解を取り出す（版を変えた比べ直しで、正解を作り直さないため）。"""
    return {j["eval_id"]: j["gold"] for j in judgments if "error" not in j and j.get("gold") is not None}
