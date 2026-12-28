"""Ollama provider for the real-world eval: a local model, no API key, no daily quota.

Eval-only. The application itself still calls Gemini until the multi-LLM redesign lands; this
file lets ``run.py live --plan ollama`` send the same prompts and schemas to a model running on
this PC through Ollama's native ``/api/chat`` endpoint with structured outputs (a JSON Schema in
``format``).

Settings (environment variables or ``.env`` values exported in the shell):

* ``OLLAMA_MODEL``           model tag, default ``qwen3.5:4b`` (fits a CPU-only laptop with 8 GB RAM)
* ``OLLAMA_BASE_URL``        default ``http://localhost:11434``
* ``OLLAMA_NUM_CTX``         context window in tokens, default 16384. Keep it fixed for a run:
                             changing it makes Ollama reload the model.
* ``OLLAMA_THINK``           ``true`` to let thinking models think first (slower), default false
* ``OLLAMA_TIMEOUT_SECONDS`` per request, default 600 (CPU-only machines are slow)

Fail-closed like the Gemini provider: a document longer than the context window is refused with
``LLM_BAD_REQUEST`` instead of being silently truncated by Ollama, which would make the
accuracy numbers look worse (or better) for the wrong reason.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

import httpx

from app.ai.base import LLMProvider, LLMResult
from app.core.errors.extraction import ErrorCode, LLMError

log = logging.getLogger(__name__)

DEFAULT_MODEL = "qwen3.5:4b"
DEFAULT_URL = "http://localhost:11434"
#: Tokens kept free for the model's answer.
OUTPUT_RESERVE = 2048


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Replace ``$ref`` pointers with the ``$defs`` they name, so any schema converter accepts it."""
    defs: dict[str, Any] = schema.get("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                target = defs[node["$ref"].rsplit("/", 1)[-1]]
                merged = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
                return walk(merged)
            return {k: walk(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    inlined: dict[str, Any] = walk(schema)
    return inlined


def _strip_code_fence(text: str) -> str:
    match = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    return match.group(1) if match else text


class OllamaProvider(LLMProvider):
    """``LLMProvider`` for a local Ollama server."""

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        num_ctx: int | None = None,
        think: bool | None = None,
        timeout_seconds: float | None = None,
        client: httpx.AsyncClient | None = None,
    ):
        self._model = model or os.environ.get("OLLAMA_MODEL") or DEFAULT_MODEL
        url = (base_url or os.environ.get("OLLAMA_BASE_URL") or DEFAULT_URL).rstrip("/")
        self.base_url = url[:-3] if url.endswith("/v1") else url  # accept the OpenAI-style URL too
        self.num_ctx = int(num_ctx or os.environ.get("OLLAMA_NUM_CTX") or 16384)
        if think is None:
            think = (os.environ.get("OLLAMA_THINK") or "false").strip().lower() in {"1", "true", "yes"}
        self.think = think
        self.timeout = float(timeout_seconds or os.environ.get("OLLAMA_TIMEOUT_SECONDS") or 600)
        self._client = client

    @property
    def provider_name(self) -> str:
        return "ollama"

    @property
    def default_model(self) -> str:
        return self._model

    def calculate_cost(self, input_tokens: int, output_tokens: int, model: str = "") -> float | None:
        return 0.0  # runs on this machine

    async def generate_json(
        self, prompt: str, json_schema: dict[str, Any], system_instruction: str = "", model: str = ""
    ) -> LLMResult:
        target = model or self._model
        approx_tokens = (len(prompt) + len(system_instruction) + len(json.dumps(json_schema))) // 4
        if approx_tokens > self.num_ctx - OUTPUT_RESERVE:
            raise LLMError(
                ErrorCode.LLM_BAD_REQUEST,
                f"Document too long for OLLAMA_NUM_CTX={self.num_ctx} (about {approx_tokens} tokens).",
            )

        messages = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})
        payload: dict[str, Any] = {
            "model": target,
            "messages": messages,
            "format": inline_refs(json_schema),
            "stream": False,
            "think": self.think,
            "options": {"temperature": 0, "num_ctx": self.num_ctx},
        }
        url = f"{self.base_url}/api/chat"
        try:
            if self._client is not None:
                response = await self._client.post(url, json=payload)
            else:
                timeout = httpx.Timeout(self.timeout, connect=5.0)
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(url, json=payload)
        except httpx.ConnectError as exc:
            raise LLMError(
                ErrorCode.LLM_NOT_CONFIGURED,
                f"Ollama is not running at {self.base_url}. Start the Ollama app or run `ollama serve`.",
            ) from exc
        except httpx.TimeoutException as exc:
            raise LLMError(ErrorCode.LLM_TIMEOUT) from exc
        except httpx.HTTPError as exc:
            raise LLMError(ErrorCode.LLM_UNAVAILABLE) from exc

        if response.status_code != 200:
            try:
                detail = str(response.json().get("error", ""))[:200]
            except ValueError:
                detail = ""
            if response.status_code == 404 or "not found" in detail.lower():
                raise LLMError(
                    ErrorCode.LLM_MODEL_NOT_FOUND, f"Model '{target}' is not pulled. Run: ollama pull {target}"
                )
            if "memory" in detail.lower():  # retrying cannot help; tell the user instead
                raise LLMError(
                    ErrorCode.LLM_NOT_CONFIGURED,
                    f"Not enough free memory for '{target}': close other apps, lower OLLAMA_NUM_CTX, "
                    "or use a smaller model such as qwen3.5:2b.",
                )
            if response.status_code >= 500:
                log.warning("Ollama HTTP %s: %s", response.status_code, detail)
                raise LLMError(ErrorCode.LLM_UNAVAILABLE)
            raise LLMError(ErrorCode.LLM_BAD_REQUEST, f"Ollama rejected the request: {detail or response.status_code}")

        try:
            data = response.json()
        except ValueError as exc:
            raise LLMError(ErrorCode.LLM_INVALID_OUTPUT) from exc
        raw_text = str((data.get("message") or {}).get("content") or "").strip()
        if not raw_text:
            raise LLMError(ErrorCode.LLM_EMPTY_OUTPUT)

        input_tokens = int(data.get("prompt_eval_count") or 0)
        if input_tokens >= self.num_ctx - 16:
            raise LLMError(ErrorCode.LLM_BAD_REQUEST, f"Ollama truncated the input to OLLAMA_NUM_CTX={self.num_ctx}.")
        if data.get("done_reason") == "length":
            raise LLMError(ErrorCode.LLM_INVALID_OUTPUT, "The answer was cut off at the context limit.")
        try:
            parsed = json.loads(_strip_code_fence(raw_text))
        except json.JSONDecodeError as exc:
            raise LLMError(ErrorCode.LLM_INVALID_OUTPUT) from exc
        if not isinstance(parsed, dict):
            raise LLMError(ErrorCode.LLM_INVALID_OUTPUT, "The model returned JSON that is not an object.")
        return LLMResult(
            data=parsed, raw_text=raw_text, input_tokens=input_tokens, output_tokens=int(data.get("eval_count") or 0)
        )
