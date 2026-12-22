"""抽出の評価の試験（偽の LLM、合成データのみ）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hibi.eval.evalset import build_set, read_jsonl
from hibi.eval.prompts import actionable, extract_user
from hibi.eval.run import decide, extract_all, judge_all, quote_found, report
from hibi.llm import Reply, parse_json
from hibi.store import Store

ME = frozenset({"me@example.jp"})


def _item(eid: str = "e001", body: str = "来週の金曜までに書類を提出してください。よろしくお願いします。") -> dict[str, Any]:
    return {
        "eval_id": eid, "category": "direct", "position": "To", "received_at": "2026-11-20T10:00:00+09:00",
        "from_name": "事務", "from_addr": "jimu@example.ac.jp", "to": "me@example.jp", "cc": "", "subject": "提出のお願い",
        "body": body, "context": [],
    }


class FakeClient:
    def __init__(self, name: str, replies: list[str]) -> None:
        self.name = name
        self.replies = replies
        self.calls: list[tuple[str, str]] = []

    def chat(self, system: str, user: str) -> Reply:
        self.calls.append((system, user))
        return Reply(self.replies.pop(0), 1.5, 100, 20)


TASK = {"kind": "todo", "title": "書類の提出", "due": "2026-11-27", "importance_hint": "medium", "assignee": "me",
        "quote": "来週の金曜までに書類を提出してください。"}


def test_parse_json_tolerates_fences() -> None:
    assert parse_json('```json\n{"items": []}\n```') == {"items": []}
    assert parse_json('はい。{"items": [1]} 以上') == {"items": [1]}
    with pytest.raises(ValueError):
        parse_json("no json")


def test_quote_found_ignores_whitespace() -> None:
    item = _item()
    assert quote_found("来週の金曜までに 書類を提出してください。", item)
    assert not quote_found("再来週までに提出", item)
    assert not quote_found("来", item)  # 短すぎる引用は数えない


def test_extract_user_contains_position_and_self() -> None:
    text = extract_user(_item(), ["me@example.jp"])
    assert "本人のアドレス: me@example.jp" in text and "本人の宛先での位置: To" in text and "提出のお願い" in text


def test_actionable_filters() -> None:
    items = [TASK, {**TASK, "assignee": "other"}, {**TASK, "kind": "fyi"}]
    assert actionable(items) == [TASK]


def test_extract_all_is_resumable(tmp_path: Path) -> None:
    out = tmp_path / "extract-local.jsonl"
    items = [_item("e001"), _item("e002")]
    client = FakeClient("qwen", [json.dumps({"items": [TASK]}), "壊れた出力"])
    assert extract_all(items, client, out, ["me@example.jp"]) == 2
    rows = read_jsonl(out)
    assert rows[0]["items"] == [TASK] and rows[1]["items"] is None
    assert extract_all(items, client, out, ["me@example.jp"]) == 0  # 済んだものは飛ばす


def test_judge_and_report(tmp_path: Path) -> None:
    items = [_item("e001")]
    outputs = {
        "qwen": {"e001": {"eval_id": "e001", "items": [TASK, {**TASK, "title": "会議", "kind": "meeting", "quote": "よろしくお願いします。"}], "stats": {"seconds": 3.0}}},
        "claude-x": {"e001": {"eval_id": "e001", "items": [TASK], "stats": {"seconds": 2.0}}},
    }
    gold = json.dumps({"gold": [{"kind": "todo", "title": "書類の提出", "due": "2026-11-27", "quote": TASK["quote"]}]})
    # 判定役：X と Y のどちらが qwen かは乱数で決まるので、応答は判定の入力を見て作る
    class Judge(FakeClient):
        def chat(self, system: str, user: str) -> Reply:
            self.calls.append((system, user))
            if "抽出結果 X" not in user:
                return Reply(gold, 1.0)
            x_part = user.split("抽出結果 X:")[1].split("抽出結果 Y:")[0]
            two = "会議" in x_part
            x = [{"index": 0, "label": "match", "gold": 0}] + ([{"index": 1, "label": "false_positive", "gold": None}] if two else [])
            y = [{"index": 0, "label": "match", "gold": 0}] + ([] if two else [{"index": 1, "label": "false_positive", "gold": None}])
            return Reply(json.dumps({"X": x, "Y": y}), 1.0)

    judge = Judge("claude-judge", [])
    out = tmp_path / "judge.jsonl"
    assert judge_all(items, outputs, judge, out, ["me@example.jp"], "set-x") == 1
    # 正解を作る呼び出しには、抽出結果を見せない
    assert len(judge.calls) == 2 and "抽出結果" not in judge.calls[0][1] and "抽出結果 X" in judge.calls[1][1]
    result = report(items, outputs, read_jsonl(out))
    q, c = result["models"]["qwen"], result["models"]["claude-x"]
    assert q["fp_rate"] == 0.5 and c["fp_rate"] == 0.0
    assert q["recall_vs_gold"] == 1.0 and c["recall_vs_gold"] == 1.0
    assert q["quote_found"] == 1.0 and q["json_ok"] == 1.0
    assert result["decision"]["ready"] and not result["decision"]["local_only"]  # 誤検出の差が 10 ポイントを超える
    assert "書類" not in json.dumps(result, ensure_ascii=False)  # 集計に件名・本文は入れない


def test_decide_rule() -> None:
    models = {
        "qwen3.8:27b": {"fp_rate": 0.15, "recall_vs_gold": 0.80},
        "claude-sonnet-5-5": {"fp_rate": 0.08, "recall_vs_gold": 0.90},
    }
    d = decide(models)
    assert d["fp_ok"] and d["recall_ok"] and d["local_only"]  # 差 0.07、比 0.889
    models["qwen3.8:27b"]["recall_vs_gold"] = 0.70
    assert not decide(models)["local_only"]


def test_build_set_dedups_and_balances() -> None:
    store = Store.memory()
    for i in range(30):
        cat = ("direct", "notice", "other")[i % 3]
        store.insert_message({
            "account": "a", "folder": "INBOX", "folder_kind": "inbox", "uidvalidity": 1, "uid": i, "message_id": f"<m{i % 25}>",
            "thread_key": f"<m{i % 25}>", "from_addr": "x@example.net", "to_addrs": "me@example.jp", "subject": "s",
            "received_at": f"2026-11-{(i % 20) + 1:02d}T10:00:00+09:00", "category": cat, "body_text": "本文" * (10 + i), "created_at": "x",
        })
    items = build_set(store, ME, total=10)
    assert len(items) == 10 and len({i["message_id"] for i in items}) == 10
    assert all(i["position"] == "To" for i in items)
    assert [i["eval_id"] for i in items] == [f"e{n:03d}" for n in range(1, 11)]


def test_review_roundtrip_and_rejected_report(tmp_path: Path) -> None:
    from hibi.eval.review import read_rejected, write_review

    items = [_item("e001")]
    gold = [{"kind": "todo", "title": "書類の提出", "due": None, "quote": TASK["quote"]},
            {"kind": "todo", "title": "お知らせを読む", "due": None, "quote": "よろしくお願いします。"}]
    judgments = [{"eval_id": "e001", "X": "qwen", "Y": "claude-x", "gold": gold,
                  "labels": {"X": [{"index": 0, "label": "match", "gold": 0}],
                             "Y": [{"index": 0, "label": "match", "gold": 0}, {"index": 1, "label": "match", "gold": 1}]}}]
    path = tmp_path / "review.md"
    assert write_review(path, items, judgments) == 1  # qwen だけが逃した g1
    assert read_rejected(path) == set()
    path.write_text(path.read_text().replace("- [ ] タスクではない", "- [x] タスクではない"))
    assert read_rejected(path) == {("e001", 1)}
    outputs = {"qwen": {"e001": {"items": [TASK]}}, "claude-x": {"e001": {"items": [TASK, TASK]}}}
    before = report(items, outputs, judgments)
    after = report(items, outputs, judgments, read_rejected(path))
    assert before["models"]["qwen"]["recall_vs_gold"] == 0.5 and after["models"]["qwen"]["recall_vs_gold"] == 1.0
    # 「タスクではない」とした正解に当たった項目は誤検出に数え直す
    assert after["models"]["claude-x"]["fp_rate"] == 0.5 and after["gold_rejected"] == 1


def test_prompt_versions() -> None:
    from hibi.eval.prompts import PROMPTS, output_key

    assert "学内" in PROMPTS["extract-v2"] and "学内（大学の事務" not in PROMPTS["extract-v1"]
    assert output_key("qwen", "extract-v1") == "qwen" and output_key("qwen", "extract-v2") == "qwen@extract-v2"


def test_judge_reuses_gold(tmp_path: Path) -> None:
    items = [_item("e001")]
    outputs = {"a": {"e001": {"items": []}}, "b": {"e001": {"items": []}}}
    judge = FakeClient("j", [])
    judge_all(items, outputs, judge, tmp_path / "j.jsonl", ["me@example.jp"], "s", gold_cache={"e001": [{"kind": "todo"}]})
    assert judge.calls == []  # 正解は使い回し、抽出結果が空なので照らし合わせもしない
    assert read_jsonl(tmp_path / "j.jsonl")[0]["gold"] == [{"kind": "todo"}]


def test_other_local_model_gets_its_own_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hibi.eval import commands
    from hibi.llm import LOCAL_MODEL

    assert commands._model_tag(LOCAL_MODEL) == ""  # 本番のモデルは今までどおりのファイル名
    assert commands._model_tag("hf.co/ggml-org/Qwen4-35B-A3B-GGUF:Q8_0") == "-hf.co_ggml_org_qwen4_35b_a3b_gguf_q8_0"
    assert commands._judge_file(tmp_path, "extract-v1", "qwen4:35b").name == "judge-qwen4_35b.jsonl"
    # 比べる相手の出力を、モデルの名前で選ぶ
    for name, model in (("extract-local.jsonl", LOCAL_MODEL), ("extract-local-qwen4_35b.jsonl", "qwen4:35b"),
                        ("extract-claude.jsonl", commands.CLAUDE_EXTRACT_MODEL)):
        (tmp_path / name).write_text(json.dumps({"eval_id": "e001", "model": model, "items": []}) + "\n", encoding="utf-8")
    assert set(commands._pair(tmp_path, "extract-v1", "qwen4:35b")) == {"qwen4:35b", commands.CLAUDE_EXTRACT_MODEL}
    assert set(commands._pair(tmp_path, "extract-v1")) == {LOCAL_MODEL, commands.CLAUDE_EXTRACT_MODEL}


def test_think_client_payload_and_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from hibi import llm
    from hibi.eval import commands

    sent: list[dict[str, Any]] = []

    def fake_post(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
        sent.append(payload)
        return {"message": {"content": "{}", "thinking": "考えた"}}

    monkeypatch.setattr(llm, "_post", fake_post)
    plain, deep = llm.OllamaClient("qwen4:35b"), llm.OllamaClient("qwen4:35b", think="high")
    assert plain.name == "qwen4:35b" and deep.name == "qwen4:35b think=high"
    plain.chat("s", "u")
    assert deep.chat("s", "u").content == "{}"  # 思考の中身は答えに混ぜない
    assert sent[0]["think"] is False and sent[0]["options"]["num_predict"] == llm.MAX_OUTPUT_TOKENS
    assert sent[1]["think"] == "high" and sent[1]["options"]["num_predict"] == llm.THINK_MAX_OUTPUT_TOKENS
    with pytest.raises(ValueError):
        llm.OllamaClient("qwen4:35b", think="huge")
    # 思考ありの出力は、思考なしと別のファイルになる
    assert commands._judge_file(tmp_path, "extract-v1", llm.local_name("qwen4:35b", "high")).name == "judge-qwen4_35b_think_high.jsonl"


def test_local_openai_client_payload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from hibi import llm
    from hibi.eval import commands

    sent: list[tuple[str, dict[str, Any], dict[str, str] | None]] = []

    def fake_post(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
        sent.append((url, payload, headers))
        return {"choices": [{"message": {"content": "{}"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}

    monkeypatch.setattr(llm, "_post", fake_post)
    client = commands._client(tmp_path, "local", "unsloth/m:Q4", None, None, "openai", "http://127.0.0.1:8000/")
    reply = client.chat("s", "u")
    url, payload, headers = sent[0]
    assert url == "http://127.0.0.1:8000/v1/chat/completions" and headers is None  # 鍵なし
    assert payload["reasoning_effort"] == "none" and payload["seed"] == llm.SEED
    assert payload["temperature"] == llm.TEMPERATURE and payload["max_tokens"] == llm.MAX_OUTPUT_TOKENS
    assert (reply.prompt_tokens, reply.output_tokens) == (5, 2)
    with pytest.raises(SystemExit):
        commands._client(tmp_path, "local", "m", None, None, "openai", None)  # url が要る
    with pytest.raises(SystemExit):
        commands._client(tmp_path, "local", "m", "high", None, "openai", "http://x")  # think とは併用しない
