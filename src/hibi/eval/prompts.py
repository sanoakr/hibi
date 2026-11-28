"""抽出と判定のプロンプト（design.md §7.2・§7.3）。抽出のプロンプトは本番と共通にする。"""
from __future__ import annotations

import json
from typing import Any

EXTRACT_VERSION = "extract-v1"
BASE_VERSION = EXTRACT_VERSION
KINDS = ("reply", "todo", "deadline", "meeting", "fyi")
ACTION_KINDS = ("reply", "todo", "deadline", "meeting")
BODY_LIMIT_CHARS = 8000
CONTEXT_LIMIT_CHARS = 600

EXTRACT_SYSTEM = """あなたは大学教員のメールから、本人がやるべきことを抜き出す係です。出力は JSON だけにします。

本人（受信者）のアドレスは「本人のアドレス」に示します。宛先で本人が To か CC かも示します。

抜き出すもの（kind）:
- reply: 本人が返信・回答する必要がある（質問された、出欠や日程の返事を求められた）
- todo: 本人がやる作業（書類の提出、確認、手続き、準備）
- deadline: 本人に関係する締切・期日そのもの（提出期限、申込期限）
- meeting: 本人が出る会議・面談・行事の依頼や日程
- fyi: 本人の作業ではないが、知っておくべき重要な連絡（任意。少なめに）

守ること:
- 本人がやることだけを reply / todo / deadline / meeting にする。他の人への依頼、CC で共有されただけの依頼、「〜していただけると」の提案で本人に向いていないものは、assignee を other にする
- 誰がやるのか分からなければ assignee を unclear にする
- 一斉送信の宣伝・広告・ニュースレターからは何も抜き出さない（必要なら fyi も出さない）
- quote には、根拠となる本文の文を一字一句そのまま写す（要約しない。30〜120 字程度）
- due は本文から分かるときだけ。受信の日時を基準に絶対の日付にする（YYYY-MM-DD、時刻があれば YYYY-MM-DDTHH:MM）。分からなければ null
- importance_hint は high / medium / low
- 何も無ければ items を空にする

出力の形:
{"items": [{"kind": "reply", "title": "短い件名（日本語、40 字以内）", "due": null, "importance_hint": "medium", "assignee": "me", "quote": "本文の逐語の引用"}]}"""


# v2（2026-11-21）：v1 の評価で、学内の通知の締切・手続きを両モデルとも逃していた（qwen 3/22、Claude 10/22）。
# 学内からの一斉送信でも、本人が対象の依頼は拾うと明示し、小さな依頼も項目にする。
EXTRACT_SYSTEM_V2 = EXTRACT_SYSTEM.replace(
    "- 一斉送信の宣伝・広告・ニュースレターからは何も抜き出さない（必要なら fyi も出さない）",
    "- 宣伝・広告・ニュースレター・外部の案内（セミナーや製品の勧誘など）からは何も抜き出さない\n"
    "- ただし学内（大学の事務・学部・学科・委員会・図書館など）からの通知は、全教員向けの一斉送信でも、"
    "本人が対象になる提出・回答・登録・申請・確認・出席の依頼や締切があれば、todo / deadline として抜き出す（assignee は me）。"
    "対象が一部の人に限られ、本人が当てはまるか分からなければ assignee を unclear にする\n"
    "- 依頼が複数あれば別々の項目にする。確認・回答・提出など、本人に求められている行動は小さくても項目にする",
)
PROMPTS = {"extract-v1": EXTRACT_SYSTEM, "extract-v2": EXTRACT_SYSTEM_V2}


def output_key(model: str, version: str) -> str:
    """出力の名前（v1 はモデル名のまま、ほかの版は `モデル@版`）。"""
    return model if version == BASE_VERSION else f"{model}@{version}"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n…（以下略）"


def extract_user(item: dict[str, Any], self_addresses: list[str]) -> str:
    """評価セットの 1 件（本番では 1 通）を、抽出の入力にする。"""
    lines = [
        f"本人のアドレス: {', '.join(self_addresses)}",
        f"本人の宛先での位置: {item['position']}",
        f"送り手の区分: {item['category']}",
        f"受信の日時: {item['received_at']}",
        f"差出人: {item['from_name']} <{item['from_addr']}>",
        f"宛先 To: {item['to']}",
        f"宛先 Cc: {item['cc'] or 'なし'}",
        f"件名: {item['subject']}",
    ]
    if item.get("context"):
        lines.append("\nスレッドの直前のメール（短く）:")
        for ctx in item["context"]:
            lines.append(f"- {ctx['from']}（{ctx['date']}）: {_clip(ctx['body'], CONTEXT_LIMIT_CHARS)}")
    lines.append("\n本文:\n" + _clip(item["body"], BODY_LIMIT_CHARS))
    return "\n".join(lines)


GOLD_SYSTEM = """あなたは評価の判定役です。大学教員（本人）に届いたメールを読み、本人がやるべきことの正解の一覧を作ります。出力は JSON だけにします。

正解に入れるもの: 本人が返信すべきこと（reply）、本人がやる作業（todo）、本人に関係する締切（deadline）、本人が出る会議・面談の依頼（meeting）。
入れないもの: 他の人への依頼、CC で共有されただけで本人に向いていない依頼、広告・宣伝、単なるお知らせ。
期限（due）は本文から分かるときだけ、受信の日時を基準に絶対の日付（YYYY-MM-DD、時刻があれば YYYY-MM-DDTHH:MM）にする。

出力の形:
{"gold": [{"kind": "reply", "title": "短い件名", "due": null, "quote": "根拠の本文（逐語）"}], "notes": "判断に迷った点（任意、短く）"}"""


MATCH_SYSTEM = """あなたは評価の判定役です。メール・正解の一覧・2 つの抽出結果（X と Y。どちらがどのモデルかは伏せてある）を読み、抽出結果の項目を 1 つずつ判定します。出力は JSON だけにします。

各項目の label:
- match: 正解のどれかに当たり、期限も正しい（gold に正解の番号を書く）
- due_error: 正解のどれかに当たるが、期限が違う・期限を作り出している（gold に番号）
- valid_extra: 正解に無いが、読み直すと本人がやるべき正当な項目（正解の見落とし）
- assignee_error: 他の人がやること・CC で共有されただけのことを、本人の項目にしている
- false_positive: 本人がやることではない、本文に無い、広告・お知らせを項目にしている
- duplicate: 同じ結果の中で、別の項目と同じことを繰り返している

assignee が other / unclear の項目と、kind が fyi の項目は判定しない（入力にも含めない）。
判定は厳しすぎず、件名の言い回しの違いは問わない。

出力の形:
{"X": [{"index": 0, "label": "match", "gold": 0}], "Y": [{"index": 0, "label": "false_positive", "gold": null}], "notes": "短く（任意）"}"""


def gold_user(item: dict[str, Any], self_addresses: list[str]) -> str:
    return extract_user(item, self_addresses)


def match_user(item: dict[str, Any], self_addresses: list[str], gold: list[dict[str, Any]], x: list[dict[str, Any]], y: list[dict[str, Any]]) -> str:
    def numbered(items: list[dict[str, Any]]) -> str:
        return json.dumps([{"index": i, **it} for i, it in enumerate(items)], ensure_ascii=False, indent=1)

    return (
        extract_user(item, self_addresses)
        + "\n\n正解の一覧（gold、番号は 0 から）:\n" + numbered(gold)
        + "\n\n抽出結果 X:\n" + numbered(x)
        + "\n\n抽出結果 Y:\n" + numbered(y)
    )


def actionable(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """判定の対象：本人の作業（assignee が me で、kind が fyi 以外）。"""
    return [it for it in items if it.get("assignee") == "me" and it.get("kind") in ACTION_KINDS]
