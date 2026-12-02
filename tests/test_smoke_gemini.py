"""tooling/smoke_gemini.py builds the same delimited prompt as the service (no network in CI)."""

from __future__ import annotations

from typing import Any

import pytest

from app.ai.base import LLMResult
from app.ai.providers.gemini import GeminiProvider
from tooling import smoke_gemini


async def test_smoke_script_sends_a_delimited_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, str] = {}

    async def fake_generate_json(
        self: GeminiProvider, prompt: str, json_schema: dict[str, Any], system_instruction: str = "", model: str = ""
    ) -> LLMResult:
        seen["prompt"], seen["system"] = prompt, system_instruction
        return LLMResult(data=dict(smoke_gemini.EXPECTED), raw_text="{}", input_tokens=10, output_tokens=5)

    monkeypatch.setattr(GeminiProvider, "generate_json", fake_generate_json)

    assert await smoke_gemini.main("gemini-3.8-flash") == 0
    boundary = seen["prompt"].split("<")[1].split(">")[0]
    assert boundary.startswith("DOC-")
    assert boundary in seen["system"]
