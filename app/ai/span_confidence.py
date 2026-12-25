"""Span-level OCR confidence: how well were the characters behind one extracted value read?

The document-level OCR confidence is a mean over every word on every page, so a badly
read account number on an otherwise clean page still scores high. This module finds
the OCR words that make up an extracted value and returns the confidence of its
weakest word.

Matching works on the normalised character stream (the same normalisation as
``app.ai.confidence.normalise_text``: NFKC, casefold, punctuation removed) with word
boundaries respected, so OCR splitting or joining tokens around punctuation
(``"1,234.56"`` vs ``"1,234" ".56"``) does not matter, but a value never matches the
middle of a longer token (``"12"`` does not match ``"2012"``).

For every occurrence the score is the MIN confidence of the words it covers; the
result is the MAX over occurrences (the value is supported if at least one occurrence
was read confidently). ``None`` means "no evidence either way": no words (native PDF
or text), a null/list/dict/bool value, or no occurrence (grounding handles that).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from typing import Any

from app.ocr.schemas import OCRWord

#: An occurrence may cover a few more tokens than the value has (OCR splits "1,234.56" into three).
EXTRA_TOKENS = 2


def _normalise(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    value = re.sub(r"[^\w\s]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _number_forms(value: float) -> list[str]:
    """Surface forms a number can take on the page, as normalised digit strings."""
    forms = {f"{value:.2f}", repr(value) if isinstance(value, float) else str(value)}
    if float(value).is_integer():
        forms.add(str(int(value)))
    return [f for f in (_normalise(x.lstrip("-")) for x in forms) if f]


class _Stream:
    """Normalised OCR tokens joined into one string, with token boundaries and word indices."""

    def __init__(self, words: Sequence[OCRWord]) -> None:
        self.words = words
        parts: list[str] = []
        self.token_word: list[int] = []  # token index -> word index
        self.starts: dict[int, int] = {}  # char offset -> token index starting there
        self.ends: dict[int, int] = {}  # char offset -> token index ending there
        offset = 0
        for wi, word in enumerate(words):
            for token in _normalise(word.text).split():
                ti = len(self.token_word)
                self.token_word.append(wi)
                self.starts[offset] = ti
                parts.append(token)
                offset += len(token)
                self.ends[offset] = ti
        self.text = "".join(parts)

    def best(self, needle: str, max_tokens: int) -> float | None:
        best: float | None = None
        pos = self.text.find(needle)
        while pos >= 0:
            first, last = self.starts.get(pos), self.ends.get(pos + len(needle))
            if first is not None and last is not None and last - first + 1 <= max_tokens:
                confs = [
                    c
                    for wi in sorted({self.token_word[t] for t in range(first, last + 1)})
                    if (c := self.words[wi].conf) is not None
                ]
                if confs:
                    score = min(confs)
                    best = score if best is None else max(best, score)
            pos = self.text.find(needle, pos + 1)
        return best


def span_confidence(value: Any, words: Sequence[OCRWord], _stream: _Stream | None = None) -> float | None:
    """Confidence (0..1) of the weakest OCR word behind ``value``'s best occurrence, or ``None``."""
    if not words or value is None or isinstance(value, (bool, list, dict)):
        return None
    if isinstance(value, (int, float)):
        forms = _number_forms(value)
    else:
        norm = _normalise(str(value))
        forms = [norm] if norm else []
    if not forms:
        return None
    stream = _stream or _Stream(words)
    best: float | None = None
    for form in forms:
        n_tokens = len(form.split())
        score = stream.best(form.replace(" ", ""), n_tokens + EXTRA_TOKENS)
        if score is not None:
            best = score if best is None else max(best, score)
    return best


def span_confidences(values: dict[str, Any], words: Sequence[OCRWord]) -> dict[str, float | None]:
    """:func:`span_confidence` for many values, building the word index once."""
    if not words:
        return {k: None for k in values}
    stream = _Stream(words)
    return {k: span_confidence(v, words, stream) for k, v in values.items()}
