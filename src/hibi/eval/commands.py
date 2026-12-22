"""`hibi eval ...`：抽出の評価のコマンド。画面に出すのは件数と割合だけ（会話ログ経由で kioku に残るため）。"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

from hibi.config import hibi_home, load_config
from hibi.eval.evalset import SET_FILE, build_set, eval_dir, new_set_id, read_jsonl, write_private_jsonl
from hibi.eval.prompts import BASE_VERSION, PROMPTS, output_key
from hibi.eval.review import REVIEW_FILE, read_rejected, write_review
from hibi.eval.run import extract_all, gold_from, judge_all, load_outputs, report
from hibi.llm import LOCAL_MODEL, THINK_LEVELS, LocalOpenAIClient, OllamaClient, OpenAICompatClient, local_name
from hibi.store import Store

EXIT_OK = 0
EXIT_ERROR = 1
CLAUDE_EXTRACT_MODEL = "claude-sonnet-5-5"
# 判定役は、抽出に使う Claude とは別のモデルにする（自分の出力をひいきするのを少しでも避ける）
JUDGE_MODEL = "claude-opus-5-5"
REPORT_FILE = "report.json"
VERSIONS = {"v1": "extract-v1", "v2": "extract-v2"}


def _suffix(version: str) -> str:
    return "" if version == BASE_VERSION else "-" + version.removeprefix("extract-")


def _model_tag(local_model: str) -> str:
    """本番のローカルモデル以外と比べるときに、ファイル名に付ける印（本番のモデルなら空）。"""
    if local_model == LOCAL_MODEL:
        return ""
    return "-" + re.sub(r"[^a-z0-9.]+", "_", local_model.lower()).strip("_")


def _judge_file(set_dir: Path, version: str, local_model: str = LOCAL_MODEL) -> Path:
    return set_dir / f"judge{_model_tag(local_model)}{_suffix(version)}.jsonl"


def _latest(rows: list[dict]) -> list[dict]:  # type: ignore[type-arg]
    return list({r["eval_id"]: r for r in rows}.values())


def _pair(set_dir: Path, version: str, local_model: str = LOCAL_MODEL) -> dict:  # type: ignore[type-arg]
    """その版の、ローカルと Claude の出力。"""
    outputs = load_outputs(set_dir)
    keys = [output_key(local_model, version), output_key(CLAUDE_EXTRACT_MODEL, version)]
    missing = [k for k in keys if k not in outputs]
    if missing:
        raise SystemExit(f"抽出結果がありません: {missing}")
    return {k: outputs[k] for k in keys}


def _set_dir(home: Path, set_id: str) -> Path:
    path = home / "eval" / set_id
    if not (path / SET_FILE).exists():
        raise SystemExit(f"評価セットがありません: {path / SET_FILE}")
    return path


def _client(home: Path, key: str, local_model: str = LOCAL_MODEL, think: str | None = None,  # type: ignore[no-untyped-def]
            max_output: int | None = None, engine: str = "ollama", url: str | None = None):
    if key == "local" and engine == "openai":
        if think:
            raise SystemExit("--engine openai では --think は使えない（思考は切る）")
        if not url:
            raise SystemExit("--engine openai には --url が要る（例: http://127.0.0.1:8000）")
        return LocalOpenAIClient(local_model, url, max_output)
    if key == "local":
        return OllamaClient(local_model, think=think, max_output=max_output)
    if key == "claude":
        return OpenAICompatClient(CLAUDE_EXTRACT_MODEL, home)
    raise SystemExit(f"モデルは local か claude: {key}")


def cmd_build(args: argparse.Namespace) -> int:
    home = hibi_home()
    config = load_config(home)
    store = Store.open(home)
    try:
        items = build_set(store, config.self_addresses, args.total)
    finally:
        store.close()
    set_id = new_set_id()
    path = eval_dir(home, set_id) / SET_FILE
    write_private_jsonl(path, items)
    print(f"評価セット {set_id}: {len(items)} 通（{path}、権限 600）")
    print("  区分:", dict(Counter(i["category"] for i in items)))
    print("  宛先での位置:", dict(Counter(i["position"] for i in items)))
    lengths = sorted(len(i["body"]) for i in items)
    if lengths:
        print(f"  本文の字数: 最短 {lengths[0]}・中央 {lengths[len(lengths) // 2]}・最長 {lengths[-1]}、スレッドの文脈つき {sum(1 for i in items if i['context'])} 通")
    return EXIT_OK


def cmd_extract(args: argparse.Namespace) -> int:
    home = hibi_home()
    config = load_config(home)
    set_dir = _set_dir(home, args.set)
    items = read_jsonl(set_dir / SET_FILE)
    client = _client(home, args.model, args.local_model, args.think, args.max_output, args.engine, args.url)
    version = VERSIONS[args.prompt]
    tag = _model_tag(local_name(args.local_model, args.think)) if args.model == "local" else ""
    out = set_dir / f"extract-{args.model}{tag}{_suffix(version)}{args.tag}.jsonl"
    n = extract_all(items, client, out, sorted(config.self_addresses), args.limit,
                    progress=lambda s: print(s, flush=True) if args.verbose else None, version=version)
    rows = list({r["eval_id"]: r for r in read_jsonl(out)}.values())
    ok = sum(1 for r in rows if r.get("items") is not None)
    failed = sum(1 for r in rows if "error" in r)
    print(f"{client.name}: 今回 {n} 通、計 {len(rows)}/{len(items)} 通（JSON として読めた {ok}、失敗 {failed}）")
    return EXIT_OK


def cmd_judge(args: argparse.Namespace) -> int:
    home = hibi_home()
    config = load_config(home)
    set_dir = _set_dir(home, args.set)
    items = read_jsonl(set_dir / SET_FILE)
    version = VERSIONS[args.prompt]
    local = local_name(args.local_model, args.think)
    outputs = _pair(set_dir, version, local)
    judge = OpenAICompatClient(JUDGE_MODEL, home)
    out = _judge_file(set_dir, version, local)
    # 正解は v1 の判定で作ったものを使い回す（版をまたいで同じ正解で比べる）
    gold_cache = gold_from(_latest(read_jsonl(_judge_file(set_dir, BASE_VERSION))))
    n = judge_all(items, outputs, judge, out, sorted(config.self_addresses), args.set, args.limit,
                  progress=lambda s: print(s, flush=True) if args.verbose else None, gold_cache=gold_cache)
    rows = list({r["eval_id"]: r for r in read_jsonl(out)}.values())
    print(f"判定（{judge.name}）: 今回 {n} 通、計 {len(rows)}/{len(items)} 通（失敗 {sum(1 for r in rows if 'error' in r)}）")
    return EXIT_OK


def cmd_report(args: argparse.Namespace) -> int:
    home = hibi_home()
    set_dir = _set_dir(home, args.set)
    version = VERSIONS[args.prompt]
    items = read_jsonl(set_dir / SET_FILE)
    if args.half != "all":
        # 評価の id の番号の偶奇で半分に分ける（odd で調整し、even で確かめる）
        parity = 1 if args.half == "odd" else 0
        items = [it for it in items if int(it["eval_id"][1:]) % 2 == parity]
    local = local_name(args.local_model, args.think)
    judgments = _latest(read_jsonl(_judge_file(set_dir, version, local)))
    rejected = read_rejected(set_dir / REVIEW_FILE)
    result = report(items, _pair(set_dir, version, local), judgments, rejected)
    result["prompt"] = version
    result["half"] = args.half
    name = f"report{_model_tag(local)}{_suffix(version)}-{args.half}.json"
    (set_dir / name).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return EXIT_OK


def cmd_review(args: argparse.Namespace) -> int:
    home = hibi_home()
    set_dir = _set_dir(home, args.set)
    path = set_dir / REVIEW_FILE
    if path.exists() and not args.force:
        print(f"すでにあります（印を消さないため書き直しません。--force で書き直す）: {path}")
        return EXIT_OK
    n = write_review(path, read_jsonl(set_dir / SET_FILE), _latest(read_jsonl(_judge_file(set_dir, BASE_VERSION))))
    print(f"確認用のファイル: {path}（権限 600、{n} 項目）")
    return EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    ev = sub.add_parser("eval", help=f"抽出の評価（ローカルモデル（既定 {LOCAL_MODEL}）と Claude を比べる。design.md §7.3）")
    ev_sub = ev.add_subparsers(dest="eval_command", required=True)
    build = ev_sub.add_parser("build", help="評価セットを選ぶ（キャッシュの本文から、区分と長さで偏りなく）")
    build.add_argument("--total", type=int, default=200)
    build.set_defaults(func=cmd_build)
    extract = ev_sub.add_parser("extract", help="抽出を実行する（途中から続けられる）")
    extract.add_argument("--set", required=True)
    extract.add_argument("--model", required=True, choices=("local", "claude"))
    extract.add_argument("--prompt", choices=tuple(VERSIONS), default="v1")
    extract.add_argument("--local-model", default=LOCAL_MODEL, help=f"比べるローカルのモデル（既定 {LOCAL_MODEL}、本番と同じ）")
    extract.add_argument("--think", choices=THINK_LEVELS, help="ローカルのモデルに思考させる深さ（既定は思考なし、本番と同じ）")
    extract.add_argument("--max-output", type=int, help="ローカルのモデルの出力の上限（トークン）。指定しなくても考えるモデル用")
    extract.add_argument("--engine", choices=("ollama", "openai"), default="ollama", help="ローカルのエンジン（openai は Splash など、鍵なしの OpenAI 形式）")
    extract.add_argument("--url", help="--engine openai のサーバーの URL（例: http://127.0.0.1:8000）")
    extract.add_argument("--tag", default="", help="出力ファイル名の末尾に足す印（例: -r2。同じモデルを測り直すとき）")
    extract.add_argument("--limit", type=int)
    extract.add_argument("-v", "--verbose", action="store_true")
    extract.set_defaults(func=cmd_extract)
    judge = ev_sub.add_parser("judge", help="正解を作り、2 つの抽出結果を伏せて判定する（Claude、途中から続けられる）")
    judge.add_argument("--set", required=True)
    judge.add_argument("--prompt", choices=tuple(VERSIONS), default="v1")
    judge.add_argument("--local-model", default=LOCAL_MODEL, help=f"比べるローカルのモデル（既定 {LOCAL_MODEL}、本番と同じ）")
    judge.add_argument("--think", choices=THINK_LEVELS, help="ローカルのモデルに思考させる深さ（既定は思考なし、本番と同じ）")
    judge.add_argument("--limit", type=int)
    judge.add_argument("-v", "--verbose", action="store_true")
    judge.set_defaults(func=cmd_judge)
    rep = ev_sub.add_parser("report", help="集計する（件数と割合だけ）")
    rep.add_argument("--set", required=True)
    rep.add_argument("--prompt", choices=tuple(VERSIONS), default="v1")
    rep.add_argument("--local-model", default=LOCAL_MODEL, help=f"比べるローカルのモデル（既定 {LOCAL_MODEL}、本番と同じ）")
    rep.add_argument("--think", choices=THINK_LEVELS, help="ローカルのモデルに思考させる深さ（既定は思考なし、本番と同じ）")
    rep.add_argument("--half", choices=("all", "odd", "even"), default="all")
    rep.set_defaults(func=cmd_report)
    review = ev_sub.add_parser("review", help="モデルが逃した正解を、本人が確かめるファイルに書き出す（会話には出さない）")
    review.add_argument("--set", required=True)
    review.add_argument("--force", action="store_true")
    review.set_defaults(func=cmd_review)
