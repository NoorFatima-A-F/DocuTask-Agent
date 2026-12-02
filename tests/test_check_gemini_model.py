"""tooling/check_gemini_model.py: parsing and reporting (the network call is not exercised in CI)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from app.core.config import settings
from tooling import check_gemini_model as tool

PAGES: list[dict[str, Any]] = [
    {
        "models": [
            {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent", "countTokens"]},
            {"name": "models/gemini-3.8-flash-tts", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/text-embedding", "supportedGenerationMethods": ["embedContent"]},
        ],
        "nextPageToken": "p2",
    },
    {"models": [{"name": "models/gemini-3.5-flash-lite", "supportedGenerationMethods": ["generateContent"]}]},
]


def test_only_generate_content_models_across_pages() -> None:
    assert tool.generate_content_models(PAGES) == {"gemini-3.8-flash", "gemini-3.8-flash-tts", "gemini-3.5-flash-lite"}


def test_report_flags_missing_configured_and_unknown_priced_models() -> None:
    available = tool.generate_content_models(PAGES)
    ok, lines = tool.report(available, "gemini-3.8-flash", ["gemini-3.8-flash", "gemini-3.6-flash"])
    assert ok and lines == [
        "configured model 'gemini-3.8-flash': OK",
        "pricing-table models not available to this key: gemini-3.6-flash",
    ]
    ok, lines = tool.report(available, "gemini-1.5-pro", [])
    assert not ok and "NOT AVAILABLE" in lines[0]


@respx.mock
def test_fetch_follows_pagination_and_sends_key_in_header() -> None:
    route = respx.get(tool.MODELS_URL).mock(
        side_effect=[httpx.Response(200, json=PAGES[0]), httpx.Response(200, json=PAGES[1])]
    )
    pages = tool.fetch_pages("test-key")
    assert len(pages) == 2 and route.call_count == 2
    assert all(c.request.headers["x-goog-api-key"] == "test-key" for c in route.calls)
    assert "key=" not in str(route.calls[0].request.url)  # never in the URL (it would be logged)
    assert route.calls[1].request.url.params["pageToken"] == "p2"


def test_main_without_a_key_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "GEMINI_API_KEY", None)
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", None)
    assert tool.main() == 2
