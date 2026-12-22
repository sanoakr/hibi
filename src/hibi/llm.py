"""LLM の呼び出し（design.md §7.1）。ローカルの Ollama と、OpenAI 形式の API（LiteLLM 経由の Claude）。

Ollama の設定は kioku と揃える（think なし、温度 0.1）。num_ctx はジョブごとに違うと読み込み直しになるので、Ollama の既定（OLLAMA_CONTEXT_LENGTH）と kioku に合わせて 32768 にする。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from hibi.secrets import read_secret

OLLAMA_URL = "http://127.0.0.1:11434"
LOCAL_MODEL = "qwen3.8:27b"
NUM_CTX = 32768  # Ollama の既定と kioku（対象の抽出）に合わせる（2026-11-22）
TEMPERATURE = 0.1
SEED = 42
KEEP_ALIVE = "30m"
MAX_OUTPUT_TOKENS = 4096
# 思考あり（評価で試すとき）は、思考の分も出力に数えるので上限を広げ、Qwen の推奨のサンプリングにする
THINK_MAX_OUTPUT_TOKENS = 32768
THINK_TEMPERATURE = 1.0
THINK_TOP_P = 0.95
THINK_TOP_K = 20
THINK_LEVELS = ("low", "medium", "high", "xhigh", "max")
REQUEST_TIMEOUT_S = 600
LITELLM_URL = os.environ.get("HIBI_LITELLM_URL", "")  # LiteLLM などの OpenAI 互換ゲートウェイ。Claude で評価するときだけ使う
LITELLM_SECRET = "litellm"
NS_PER_S = 1e9
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


@dataclass
class Reply:
    content: str
    seconds: float
    prompt_tokens: int | None = None
    output_tokens: int | None = None

    def stats(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("content")
        return d


class ChatClient(Protocol):
    name: str

    def chat(self, system: str, user: str) -> Reply: ...


def _post(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
    req = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as res:
        return json.load(res)


def local_name(model: str, think: str | None = None) -> str:
    """出力に記録するローカルモデルの名前。思考ありは深さを添えて、思考なしの出力と分ける。"""
    return f"{model} think={think}" if think else model


class OllamaClient:
    def __init__(self, model: str = LOCAL_MODEL, url: str = OLLAMA_URL, think: str | None = None,
                 max_output: int | None = None) -> None:
        if not url:
            raise RuntimeError("HIBI_LITELLM_URL is not set (required to evaluate with Claude)")
        if think is not None and think not in THINK_LEVELS:
            raise ValueError(f"think は {THINK_LEVELS} のどれか")
        self.model, self.url, self.think = model, url.rstrip("/"), think
        # いつも考えるモデル（指定しなくても思考する）は、評価で上限を広げられる
        self.max_output = max_output or (THINK_MAX_OUTPUT_TOKENS if think else MAX_OUTPUT_TOKENS)
        self.name = local_name(model, think)

    def chat(self, system: str, user: str) -> Reply:
        start = time.monotonic()
        if self.think:
            options = {"temperature": THINK_TEMPERATURE, "top_p": THINK_TOP_P, "top_k": THINK_TOP_K, "seed": SEED,
                       "num_ctx": NUM_CTX, "num_predict": self.max_output}
        else:
            options = {"temperature": TEMPERATURE, "seed": SEED, "num_ctx": NUM_CTX, "num_predict": self.max_output}
        body = _post(
            f"{self.url}/api/chat",
            {
                "model": self.model,
                "stream": False,
                "think": self.think or False,
                "keep_alive": KEEP_ALIVE,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "options": options,
            },
        )
        return Reply(body["message"]["content"], time.monotonic() - start, body.get("prompt_eval_count"), body.get("eval_count"))


class OpenAICompatClient:
    """OpenAI 形式の /v1/chat/completions（LiteLLM）。鍵は `~/.hibi/secrets/litellm`（hibi 専用の virtual key）。"""

    def __init__(self, model: str, home: Path, url: str = LITELLM_URL) -> None:
        if not url:
            raise RuntimeError("HIBI_LITELLM_URL is not set (required to evaluate with Claude)")
        self.model, self.url, self.name = model, url.rstrip("/"), model
        self._key = read_secret(home, LITELLM_SECRET)

    def chat(self, system: str, user: str) -> Reply:
        start = time.monotonic()
        body = _post(
            f"{self.url}/v1/chat/completions",
            {
                "model": self.model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "temperature": TEMPERATURE,
                "max_tokens": MAX_OUTPUT_TOKENS,
            },
            {"Authorization": f"Bearer {self._key}"},
        )
        usage = body.get("usage") or {}
        content = body["choices"][0]["message"].get("content") or ""
        return Reply(content, time.monotonic() - start, usage.get("prompt_tokens"), usage.get("completion_tokens"))


class LocalOpenAIClient:
    """ローカルの OpenAI 形式のサーバー（Splash など）。鍵なし。評価の比較用で、本番では使わない。

    Ollama と条件をそろえる（温度・seed・出力の上限）。思考は reasoning_effort で切る（think は見ない）。
    """

    def __init__(self, model: str, url: str, max_output: int | None = None) -> None:
        if not url:
            raise ValueError("url is required")
        self.model, self.url, self.name = model, url.rstrip("/"), model
        self.max_output = max_output or MAX_OUTPUT_TOKENS

    def chat(self, system: str, user: str) -> Reply:
        start = time.monotonic()
        body = _post(
            f"{self.url}/v1/chat/completions",
            {
                "model": self.model,
                "stream": False,
                "reasoning_effort": "none",
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "temperature": TEMPERATURE,
                "seed": SEED,
                "max_tokens": self.max_output,
            },
        )
        usage = body.get("usage") or {}
        content = body["choices"][0]["message"].get("content") or ""
        return Reply(content, time.monotonic() - start, usage.get("prompt_tokens"), usage.get("completion_tokens"))


class CallError(RuntimeError):
    pass


def call(client: ChatClient, system: str, user: str, retries: int = 2, sleep: Any = time.sleep) -> Reply:
    """失敗したら間を空けて取り直す。"""
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return client.chat(system, user)
        except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError, ConnectionError) as exc:
            last = exc
            sleep(10 * (attempt + 1))
    raise CallError(f"{type(last).__name__}: {last}")


def parse_json(text: str) -> Any:
    """応答から JSON を取り出す（```json の囲みや前後の文を許す）。読めなければ ValueError。"""
    stripped = _FENCE_RE.sub("", text.strip())
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        start, end = stripped.find("{"), stripped.rfind("}")
        if start >= 0 and end > start:
            return json.loads(stripped[start : end + 1])
        raise ValueError("JSON が見つからない") from None
