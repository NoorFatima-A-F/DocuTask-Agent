"""The real-world evaluation harness compares fields fairly and runs live batches safely."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.ai.confidence import normalise_text
from app.core.errors.extraction import ErrorCode, LLMError
from evals.realworld import run
from tests.fakes.llm import FakeLLMProvider


@pytest.mark.parametrize(
    ("name", "expected", "output", "score"),
    [
        ("vendor_name", "OGILVY MATHER", {"vendor_name": "Ogilvy & Mather"}, 1.0),
        ("vendor_name", "OGILVY MATHER", {"vendor_name": "Fannon-Luers Associates"}, 0.0),
        ("invoice_number", "034-0051", {"invoice_number": "0340051"}, 1.0),
        ("invoice_number", "034-0051", {"invoice_number": "0340057"}, 0.0),
        ("total_amount", 9.0, {"total_amount": 9.004}, 1.0),
        ("total_amount", 9.0, {"total_amount": None}, 0.0),
        ("transaction_date", "2018-12-25", {"transaction_date": "25/12/2018"}, 1.0),
        ("transaction_date", "2018-12-25", {"transaction_date": "26/12/2018"}, 0.0),
        # A null label is unknown, not "absent": never scored either way.
        ("full_name", None, {"full_name": None}, None),
        ("full_name", None, {"full_name": "John Doe"}, None),
        ("account_number", "", {"account_number": "900004848685"}, None),
        # Catalogue abbreviations of organisation names.
        ("vendor_name", "WALT KLEIN ASSOC", {"vendor_name": "Walt Klein & Associates, Inc."}, 1.0),
        ("vendor_name", "UNIV OF CA", {"vendor_name": "UNIVERSITY OF CALIFORNIA, DAVIS"}, 1.0),
        ("bank_name", "NationsBank", {"bank_name": "NotionsBank, N.A."}, 0.0),
        ("vendor_name", "UNIV OF CA", {"vendor_name": "University of Oregon"}, 0.0),
        ("authors", ["Ada Lovelace", "Alan Turing"], {"authors": ["Alan Turing"]}, 0.5),
        ("statement_period", "2024-01-01 - 2024-03-31", {"statement_period": "01-01-2024 to 31-03-2024"}, 1.0),
        ("statement_period", "2024-01-01 - 2024-03-31", {"statement_period": "01-01-2024 to 30-04-2024"}, 0.0),
        ("job_titles", ["Clerk"], {"work_experience": [{"title": "Clerk", "company": "X"}]}, 1.0),
        ("mentions", ["TOBACCO INSTITUTE"], {"summary": "The Tobacco Institute said ..."}, 1.0),
    ],
)
def test_score_field(name: str, expected: Any, output: dict[str, Any], score: float | None) -> None:
    assert run.score_field(name, expected, output) == score


def test_two_digit_years_ignore_the_century_only_when_flagged() -> None:
    assert run.same_date("1972-08-09", "09.08.2072", century_blind=True)
    assert not run.same_date("1972-08-09", "09.08.2072", century_blind=False)


def test_manifest_is_complete_and_never_labels_real_identity_documents() -> None:
    docs = run.load()
    assert len(docs) >= 1000 and len({d["id"] for d in docs}) == len(docs)
    assert len({d["document_type"] for d in docs}) == 14
    assert all(d["url"].startswith("https://") and d["licence"] and d["truth"] for d in docs)
    sensitive = {"passport", "national_id", "driver_license", "medical_report"}
    assert not [d["id"] for d in docs if d["document_type"] in sensitive and d["provenance"] == "real"]


@pytest.mark.parametrize("plan", list(run.PLANS))
def test_every_chunk_fits_one_free_day_and_mixes_types(plan: str) -> None:
    types = {d["id"]: d["document_type"] for d in run.load()}
    chunks: dict[int, list[str]] = {}
    for number, doc_id in run.read_chunks(plan):
        chunks.setdefault(number, []).append(doc_id)
    ids = [i for c in chunks.values() for i in c]
    assert len(ids) == len(set(ids)) and set(ids) <= set(types)
    assert list(chunks) == list(range(1, len(chunks) + 1))
    assert max(map(len, chunks.values())) < run.PLANS[plan].per_day
    assert len({types[i] for i in chunks[1]}) == 14
    assert all(len({types[i] for i in c}) >= 8 for n, c in chunks.items() if n < len(chunks))


@pytest.fixture
def small_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Five documents, chunks of two, three requests a day."""
    docs = run.evenly_mixed(run.load())[:5]
    monkeypatch.setattr(run, "RUNS", tmp_path)
    monkeypatch.setattr(run, "PLANS", {"t": run.Plan("test-model", 2, 3, 0.0)})
    monkeypatch.setattr(run, "read_chunks", lambda plan: [(i // 2 + 1, d["id"]) for i, d in enumerate(docs)])
    (tmp_path / "ocr").mkdir()
    for d in docs:
        (tmp_path / "ocr" / f"{d['id']}.json").write_text(json.dumps({"text": "some text", "confidence": 0.9}))
    return docs


def _day(docs: list[dict[str, Any]], *script: Any, chunk: int | None = None) -> int:
    return asyncio.run(run.run_live(docs, "t", chunk, provider=FakeLLMProvider(*script), wait=False))


def test_days_continue_where_the_last_one_stopped(small_plan: list[dict[str, Any]]) -> None:
    ids = [d["id"] for d in small_plan]
    assert _day(small_plan, {}, {}) == 2
    assert run.todays_ids("t", None) == ids[2:4]
    # A temporary error is repeated the same day with the spare request.
    assert _day(small_plan, LLMError(ErrorCode.LLM_UNAVAILABLE), {}, {}) == 3
    assert run.todays_ids("t", None) == ids[4:]
    assert _day(small_plan, {}) == 1
    assert run.todays_ids("t", None) == [] and _day(small_plan, {}) == 0


def test_quota_error_stops_the_day_and_loses_nothing(small_plan: list[dict[str, Any]]) -> None:
    assert _day(small_plan, {}, LLMError(ErrorCode.LLM_RATE_LIMITED), {}) == 2
    assert run.todays_ids("t", None) == [d["id"] for d in small_plan[1:3]]


def test_requests_never_exceed_the_daily_limit(small_plan: list[dict[str, Any]]) -> None:
    down = [LLMError(ErrorCode.LLM_UNAVAILABLE) for _ in range(6)]
    assert _day(small_plan, *down) == 3


def _offline() -> LLMError:
    error = LLMError(ErrorCode.LLM_TIMEOUT)
    error.__cause__ = httpx.ConnectTimeout("no internet")
    return error


def test_internet_outage_costs_no_requests_and_no_attempts(small_plan: list[dict[str, Any]]) -> None:
    ids = [d["id"] for d in small_plan]
    # More failures than the daily limit and than MAX_ATTEMPTS, then the connection returns.
    assert _day(small_plan, *[_offline() for _ in range(10)], {}, {}) == 2
    assert run.todays_ids("t", None) == ids[2:4]
    assert (run.recording("t", ids[0]) or {})["attempts"] == 1


def test_long_outage_stops_the_run_and_loses_nothing(small_plan: list[dict[str, Any]]) -> None:
    assert _day(small_plan, *[_offline() for _ in range(len(run.OFFLINE_WAITS) + 1)]) == 0
    assert run.todays_ids("t", None) == [d["id"] for d in small_plan[:2]]


def test_one_chunk_can_be_run_by_number(small_plan: list[dict[str, Any]]) -> None:
    assert _day(small_plan, {}, {}, chunk=2) == 2
    assert run.todays_ids("t", None) == [small_plan[0]["id"], small_plan[1]["id"]]


@pytest.mark.parametrize(
    ("name", "value", "text", "found"),
    [
        ("effective_date", "2001-01-19", "dated this 19th day of January, 2001 (the", True),
        ("effective_date", "2020-06-01", "as of June 1st, 2020", True),
        ("invoice_date", "1994-06-16", "INVOICE DATE: 6/ 16/94", True),
        ("invoice_date", "1994-06-16", "INVOICE DATE: 6/17/94", False),
        ("total_amount", 1036.89, "BALANCE DUE $ 1 .036 .89", True),
        ("total_amount", 36.89, "BALANCE DUE $ 1036.89", False),
        ("full_name", "Scott Farmer", "1, Farmer\n2, Scott", True),
        ("full_name", "Scott Farmer", "1, Mitchell\n2, Phyllis", False),
        ("policy_number", "SRL-003954", "Policy No SRL 003954", True),
    ],
)
def test_readable_is_tolerant_but_not_blind(name: str, value: Any, text: str, found: bool) -> None:
    assert run.readable(name, value, text, normalise_text(text)) is found


def test_abbreviations_need_two_words_and_aligned_start() -> None:
    assert not run.abbreviates("ASSOC", "Walt Klein Associates")
    assert not run.abbreviates("KLEIN ASSOC", "Walt Klein Associates")
    assert run.abbreviates("WALT KLEIN", "Walt Klein Associates")


def _receipt(store: str, total: float) -> dict[str, Any]:
    return {"store_name": store, "transaction_date": "2018-04-21", "total_amount": total}


@pytest.fixture
def compare_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Three receipts: right and grounded, wrong but grounded (an OCR misread), right but not in the text."""
    truth = _receipt("MR DIY", 14.65)
    cases = [
        ("ok", truth, "MR DIY 21/04/2018 TOTAL 14.65", 1),
        ("misread", _receipt("MR DIY", 14.63), "MR DIY 21/04/2018 TOTAL 14.63", 1),
        ("unread", truth, "MR DIY 21/04/2018 TOTAL", 2),
    ]
    docs = [{"id": i, "document_type": "receipt", "provenance": "synthetic", "truth": truth} for i, *_ in cases]
    monkeypatch.setattr(run, "RUNS", tmp_path)
    chunks = tmp_path / "t.csv"
    chunks.write_text(
        "chunk,document_type,id,approx_input_tokens\n" + "".join(f"{c},receipt,{i},10\n" for i, _, _, c in cases)
    )
    monkeypatch.setattr(run, "chunk_file", lambda plan: chunks)
    (tmp_path / "ocr").mkdir()
    (tmp_path / "live" / "t").mkdir(parents=True)
    for i, answer, text, _ in cases:
        (tmp_path / "ocr" / f"{i}.json").write_text(json.dumps({"text": text, "confidence": 0.95}))
        (tmp_path / "live" / "t" / f"{i}.json").write_text(json.dumps({"raw_text": json.dumps(answer), "seconds": 1}))
    return docs


def test_gate_compare_counts_false_accepts_and_needless_reviews(compare_plan: list[dict[str, Any]]) -> None:
    result = run.gate_compare(compare_plan, "t")
    assert set(result) == {"v1", "app"}
    for gate in result.values():
        assert gate["all"]["docs"] == 3 and gate["all"]["auto_accepted"] == 2
        assert gate["all"]["false_accept_ids"] == ["misread"] and gate["all"]["false_accept_rate"] == 0.5
        assert gate["all"]["needless_reviews"] == 1
        assert (gate["dev"]["docs"], gate["holdout"]["docs"]) == (2, 1)


def test_word_confidences_are_used_only_when_cached_and_accepted() -> None:
    class Old:
        @staticmethod
        def assess(document_type: str, data: Any, text: str, conf: Any, threshold: float) -> None: ...

    assert run.ocr_words_arg(Old, {"text": "x", "words": [[["x", 0.9]]]}) == {}

    class New:
        @staticmethod
        def assess(
            document_type: str, data: Any, text: str, conf: Any, threshold: float, ocr_words: Any = None
        ) -> None: ...

    assert run.ocr_words_arg(New, {"text": "x"}) == {}
    got = run.ocr_words_arg(New, {"text": "x", "words": [[["x", 0.9]], [["y", None]]]})
    schemas = pytest.importorskip("app.ocr.schemas")
    if not hasattr(schemas, "OCRWord"):
        assert got == {}
    else:
        assert [(w.text, w.conf) for w in got["ocr_words"]] == [("x", 0.9), ("y", None)]


def test_page_words_prefers_the_application_words() -> None:
    from types import SimpleNamespace

    ocr_page = SimpleNamespace(page_number=1, processing_method="ocr", words=[])
    native = SimpleNamespace(page_number=2, processing_method="native_pdf", words=[])
    captured = {1: [["TOTAL", 0.91]], 2: [["ignored", 0.5]]}
    assert run.page_words(ocr_page, captured) == [["TOTAL", 0.91]]
    assert run.page_words(native, captured) == []
    own = SimpleNamespace(page_number=1, processing_method="ocr", words=[SimpleNamespace(text="A", conf=0.5)])
    assert run.page_words(own, captured) == [["A", 0.5]]


def test_word_ocr_includes_scans_whose_text_layer_the_old_cache_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "RUNS", tmp_path)
    monkeypatch.setattr(run, "DATA", tmp_path)
    monkeypatch.setattr(run, "has_scanned_text_layer", lambda path: path.name == "scan.pdf")
    (tmp_path / "ocr").mkdir()
    expected = {
        "scan.pdf": ("native_pdf", True),
        "digital.pdf": ("native_pdf", False),
        "photo.jpg": ("ocr", True),
        "reread.pdf": ("native_pdf_scanned", True),
    }
    for name, (method, _) in expected.items():
        (tmp_path / name).write_bytes(b"")
        (tmp_path / "ocr" / f"{name}.json").write_text(json.dumps({"text": "x", "methods": {method: 1}}))
    got = {name: run.needs_ocr_pages({"id": name, "file": name}) for name in expected}
    assert got == {name: wanted for name, (_, wanted) in expected.items()}
    # Not downloaded yet: it cannot be ruled out, so the user is told to download it.
    (tmp_path / "digital.pdf").unlink()
    assert run.needs_ocr_pages({"id": "digital.pdf", "file": "digital.pdf"})
