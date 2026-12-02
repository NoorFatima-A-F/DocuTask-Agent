"""Check that the configured Gemini model exists for your key, and which priced models are unknown.

Lists models only (``GET /v1beta/models``); it sends no ``generateContent`` request, so it uses no
generation quota and costs nothing. Not run in CI (it needs a real key).

    GEMINI_API_KEY=... python tooling/check_gemini_model.py

Exit status: 0 when settings.GEMINI_MODEL is listed and supports generateContent, 1 otherwise,
2 when no key is set or the request fails.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

from app.core.config import GEMINI_PRICING_USD_PER_1M, settings

MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"


def generate_content_models(pages: list[dict[str, Any]]) -> set[str]:
    """Model IDs (without the ``models/`` prefix) that support generateContent."""
    return {
        str(m["name"]).removeprefix("models/")
        for page in pages
        for m in page.get("models", [])
        if "generateContent" in m.get("supportedGenerationMethods", [])
    }


def report(available: set[str], configured: str, priced: list[str]) -> tuple[bool, list[str]]:
    lines = [f"configured model {configured!r}: {'OK' if configured in available else 'NOT AVAILABLE'}"]
    unknown = sorted(m for m in priced if m not in available)
    lines.append("pricing-table models not available to this key: " + (", ".join(unknown) or "none"))
    return configured in available, lines


def fetch_pages(key: str) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    params: dict[str, str] = {"pageSize": "1000"}
    with httpx.Client(timeout=20) as client:
        while True:
            res = client.get(MODELS_URL, params=params, headers={"x-goog-api-key": key})
            res.raise_for_status()
            page = res.json()
            pages.append(page)
            token = page.get("nextPageToken")
            if not token:
                return pages
            params["pageToken"] = token


def main() -> int:
    key = settings.gemini_api_key
    if not key:
        print("No GEMINI_API_KEY / GOOGLE_API_KEY set.", file=sys.stderr)
        return 2
    try:
        pages = fetch_pages(key)
    except httpx.HTTPError as exc:
        # Never print the request (the key is in a header); the status line is enough.
        print(f"Model listing failed: {type(exc).__name__}", file=sys.stderr)
        return 2
    ok, lines = report(generate_content_models(pages), settings.GEMINI_MODEL, list(GEMINI_PRICING_USD_PER_1M))
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
