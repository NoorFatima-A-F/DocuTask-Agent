"""Span-level OCR confidence (app.ai.span_confidence) and OCR word capture/storage."""

from __future__ import annotations

import time

from app.ai.span_confidence import span_confidence, span_confidences
from app.ocr.providers.tesseract import ocr_words
from app.ocr.schemas import DocumentContent, OCRWord, PageContent, decode_words, encode_words


def w(*pairs: tuple[str, float | None]) -> list[OCRWord]:
    return [OCRWord(text=t, conf=c) for t, c in pairs]


def test_returns_weakest_word_of_the_span() -> None:
    words = w(("Account", 0.95), ("No:", 0.96), ("78439", 0.97), ("336112", 0.41), ("Date", 0.9))
    assert span_confidence("78439 336112", words) == 0.41


def test_best_occurrence_wins() -> None:
    words = w(("Total", 0.9), ("14.65", 0.35), ("Cash", 0.9), ("TOTAL", 0.9), ("14.65", 0.93))
    assert span_confidence(14.65, words) == 0.93


def test_punctuation_split_and_join_do_not_matter() -> None:
    assert span_confidence("1,234.56", w(("1,234", 0.8), (".56", 0.7))) == 0.7
    assert span_confidence("INV 001", w(("INV-001", 0.88))) == 0.88
    assert span_confidence(1234.56, w(("1.234,56", 0.9))) == 0.9


def test_numbers_match_common_surface_forms() -> None:
    assert span_confidence(14.6, w(("14.60", 0.9))) == 0.9
    assert span_confidence(58.7, w(("RM58.70", 0.6))) is None  # glued prefix: no token boundary
    assert span_confidence(1200, w(("1,200.00", 0.77))) == 0.77
    assert span_confidence(-5.0, w(("5.00", 0.8))) == 0.8


def test_never_matches_inside_a_longer_token() -> None:
    assert span_confidence("12", w(("2012", 0.99))) is None
    assert span_confidence("ECP-050634", w(("ECP-0506345", 0.99))) is None


def test_case_and_unicode_normalised() -> None:
    assert span_confidence("Walt Klein", w(("WALT", 0.9), ("KLEIN", 0.8))) == 0.8
    assert span_confidence("Inès", w(("INÈS", 0.7))) == 0.7


def test_none_cases() -> None:
    words = w(("Hello", 0.9))
    assert span_confidence("Hello", []) is None
    for value in (None, [], {}, True, ["Hello"], {"a": "Hello"}, "", "  ", "!!"):
        assert span_confidence(value, words) is None
    assert span_confidence("Goodbye", words) is None  # not found: grounding decides
    assert (
        span_confidence(
            "Hello",
            w(
                ("Hello", None),
            ),
        )
        is None
    )  # engine gave no confidence


def test_span_too_wide_is_rejected() -> None:
    # "1234" must not be stitched together from four separate single-digit words.
    assert span_confidence("1234", w(("1", 0.9), ("2", 0.9), ("3", 0.9), ("4", 0.9))) is None
    assert span_confidence("1234", w(("12", 0.9), ("34", 0.6))) == 0.6


def test_many_values_share_one_index_and_are_fast() -> None:
    words = [OCRWord(text=f"tok{i % 997}", conf=0.9) for i in range(70_000)]
    words[50_000] = OCRWord(text="78H439336112", conf=0.31)
    t0 = time.perf_counter()
    out = span_confidences({"acct": "78H439336112", "x": "tok5", "missing": "zzz", "n": None}, words)
    assert time.perf_counter() - t0 < 3.0
    assert out == {"acct": 0.31, "x": 0.9, "missing": None, "n": None}


def test_ocr_words_from_image_to_data() -> None:
    data = {"text": ["", "Total", " ", "14.65", "x"], "conf": ["-1", "96.5", "-1", 41, "bad"]}
    assert ocr_words(data) == [OCRWord(text="Total", conf=0.965), OCRWord(text="14.65", conf=0.41)]


def test_words_round_trip_compact_storage() -> None:
    words = w(("Total", 0.965), ("14.65", None))
    stored = encode_words(words)
    assert stored == [["Total", 96], ["14.65", None]]
    assert decode_words(stored) == [OCRWord(text="Total", conf=0.96), OCRWord(text="14.65", conf=None)]
    assert encode_words([]) is None
    assert decode_words(None) == []
    assert decode_words([["ok", 50], "bad", ["x"], [1, 2], ["y", "z"], ["t", True]]) == [OCRWord(text="ok", conf=0.5)]


def test_words_are_internal_and_aggregate_across_pages() -> None:
    import uuid

    p1 = PageContent(page_number=1, text="a", confidence=0.9, processing_method="ocr", words=w(("a", 0.9)))
    p2 = PageContent(page_number=2, text="b", confidence=1.0, processing_method="native_pdf")
    doc = DocumentContent(
        document_id=uuid.uuid4(), page_count=2, text="a\n\nb", pages=[p1, p2], average_confidence=0.95
    )
    assert [x.text for x in doc.words] == ["a"]
    assert "words" not in p1.model_dump()
    assert "words" not in doc.model_dump()["pages"][0]
    assert "words" not in doc.model_dump_json()
