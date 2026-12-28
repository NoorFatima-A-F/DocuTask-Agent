"""Test DocuTask on the real-world set built by ``build.py`` (all 14 document types).

    python evals/realworld/run.py ocr                       # OCR everything (offline, resumable)
    python evals/realworld/run.py ocr --rendered            # same scans, ignoring embedded text layers
    python evals/realworld/run.py live                      # today's chunk of Gemini calls (free tier)
    python evals/realworld/run.py live --plan flash-lite    # same with Flash-Lite: 3 days instead of 55
    python evals/realworld/run.py live --plan ollama        # next 50 documents on a local Ollama model
    python evals/realworld/run.py live --plan ollama --model qwen3.5:2b   # pick the local model
    powershell -ExecutionPolicy Bypass -File evals\realworld\run_ollama.ps1   # Windows: install, pull, run all
    python evals/realworld/run.py status                    # which chunks are done
    python evals/realworld/run.py report                    # score everything recorded so far
    python evals/realworld/run.py gate-compare --plan flash-lite   # gate v1 vs current gate on the recordings
    python evals/realworld/run.py ocr --words               # re-OCR scanned pages keeping word confidences

``ocr`` and ``live`` use the application's own pipeline, prompts, validator and confidence gate.
Recordings go to ``evals/realworld/runs/`` (git-ignored; they contain document text).

What is measured:

* **Text recovery** (offline): share of labelled values that are readable in the text DocuTask
  extracted, under a tolerant search (any date style, stray spaces in numbers, words in any order).
  A value that is not there cannot be extracted by any language model.
* **Gate on correct values** (offline): of the readable values, how many DocuTask's own grounding
  check accepts. The rest would go to human review even if the model answered perfectly.
* **Gate on wrong values** (offline): share of deliberately wrong values the same check accepts.
  List fields (line items, parties, authors, transactions) are left out: the application never checks them.
* **Extraction** (live): field accuracy, routing and false accepts of the full pipeline.
"""

# mypy: disable-error-code="import-untyped"
# ruff: noqa: E402, S311  (app imports need sys.path; seeded sampling, not cryptography)
from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import inspect
import json
import logging
import os
import random
import re
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict, deque
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("GEMINI_CONNECT_TIMEOUT_SECONDS", "20")  # slow home connections
os.environ.setdefault("OMP_THREAD_LIMIT", "1")  # one tesseract thread per worker process

import httpx
from dateutil import parser as date_parser
from rapidfuzz import fuzz

from app.ai.confidence import REQUIRED_FIELDS, ground_value, normalise_text

DATA, MANIFEST, RUNS = HERE / "data", HERE / "manifest", HERE / "runs"
THRESHOLD = 0.85
MIME = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
Rec = dict[str, Any]

DATE_FIELDS = {"date_of_birth", "patient_dob"}
ID_FIELDS = {
    "invoice_number",
    "po_number",
    "policy_number",
    "account_number",
    "passport_number",
    "license_number",
    "id_number",
}
#: Kept in the manifest for reference but not scored: ``topic`` has no schema field, and CUAD's contract
#: ``expiration_date`` is often calculated by the annotators ("24 months from ..."), not printed.
UNSCORED = {"topic", "expiration_date"}


def load() -> list[Rec]:
    return [
        json.loads(line)
        for p in sorted(MANIFEST.glob("*.jsonl"))
        for line in p.read_text(encoding="utf-8").splitlines()
    ]


def is_date(name: str) -> bool:
    return name in DATE_FIELDS or name.endswith("_date")


# --------------------------------------------------------------------------- comparison


def alnum(v: Any) -> str:
    return re.sub(r"[\W_]", "", str(v)).casefold()


def similar(a: Any, b: Any, cutoff: float = 85) -> bool:
    """Names: catalogues abbreviate ('OGILVY MATHER'), so compare word sets, not exact strings."""
    x, y = normalise_text(str(a)), normalise_text(str(b))
    return bool(x and y) and (
        fuzz.token_set_ratio(x, y) >= cutoff or fuzz.ratio(x.replace(" ", ""), y.replace(" ", "")) >= cutoff
    )


def abbreviates(label: Any, actual: Any) -> bool:
    """Catalogue abbreviations: 'WALT KLEIN ASSOC' for 'Walt Klein & Associates, Inc.', 'UNIV OF CA' for
    'University of California, Davis'. Every label word must start a word of the answer, in order, with the
    first words aligned; extra trailing or inserted answer words are allowed. Misreads ('NotionsBank' for
    'NationsBank') do not pass: a misread word is not a prefix of the right one."""
    lt, at = normalise_text(str(label)).split(), normalise_text(str(actual)).split()
    if len(lt) < 2 or not at or not at[0].startswith(lt[0]):
        return False
    j = 0
    for w in lt:
        while j < len(at) and not at[j].startswith(w):
            j += 1
        if j == len(at):
            return False
        j += 1
    return True


def parse_dates(v: Any) -> set[date]:
    from app.ai.field_validators import normalise_date

    if isinstance(v, str) and (iso := normalise_date(v)):  # "1st day of April, 2007" etc.
        return {date.fromisoformat(iso)}
    out = set()
    for dayfirst in (False, True):
        with contextlib.suppress(ValueError, OverflowError):
            out.add(date_parser.parse(str(v), dayfirst=dayfirst).date())
    return out


def same_date(expected: str, actual: Any, century_blind: bool) -> bool:
    """An ambiguous '05/06/2018' matches either reading; two-digit-year documents ignore the century."""
    e = date.fromisoformat(expected)
    return any(
        d == e or (century_blind and (d.day, d.month, d.year % 100) == (e.day, e.month, e.year % 100))
        for d in parse_dates(actual)
    )


def recall(expected: list[str], actual: list[str], cutoff: float = 80) -> float:
    return sum(any(similar(e, a, cutoff) for a in actual) for e in expected) / len(expected)


def score_field(name: str, expected: Any, out: Rec, century_blind: bool = False) -> float | None:
    """1.0 / 0.0 for scalars, recall for lists, None when the label cannot be compared."""
    if name in UNSCORED:
        return None
    if name == "mentions":  # generic documents: is the issuing organisation captured anywhere?
        text = normalise_text(json.dumps(out, ensure_ascii=False))
        return float(all(fuzz.partial_ratio(normalise_text(m), text) >= 85 for m in expected))
    if name == "job_titles":
        return recall(expected, [w.get("title") or "" for w in out.get("work_experience") or []])
    if name == "degrees":
        found = [" ".join(filter(None, (e.get("degree"), e.get("field_of_study")))) for e in out.get("education") or []]
        return recall(expected, found) if expected else None
    actual = out.get(name)
    if isinstance(expected, list):
        return recall(expected, [str(a) for a in actual or []]) if expected else None
    if expected is None or expected == "":
        # Unknown, not "absent": resume names were removed by the publisher but some remain in the text,
        # and hand-read utility nulls are disputed (a "Customer Number" may be the account number).
        # Answers given here are listed separately in the report (``answered_where_label_is_null``).
        return None
    if actual in (None, ""):
        return 0.0
    if isinstance(expected, (int, float)):
        try:
            return float(abs(float(actual) - expected) <= 0.01)
        except (TypeError, ValueError):
            return 0.0
    if is_date(name):
        return float(same_date(expected, actual, century_blind))
    if name == "statement_period":
        found = re.findall(r"\d{1,4}[-/. ][A-Za-z0-9]{1,9}[-/. ]\d{2,4}|[A-Za-z]{3,9}\.? \d{1,2},? \d{4}", str(actual))
        ends = [parse_dates(p) for p in expected.split(" - ")]
        return float(all(any(parse_dates(f) & e for f in found) for e in ends))
    if name == "consumption":
        return float(re.sub(r"[^\d.]", "", expected) in str(actual).replace(",", ""))
    if name in ID_FIELDS:
        return float(alnum(expected) == alnum(actual))
    if name == "abstract":
        return float(fuzz.partial_ratio(normalise_text(expected)[:600], normalise_text(str(actual))) >= 85)
    return float(similar(expected, actual) or abbreviates(expected, actual))


# --------------------------------------------------------------------------- OCR


def page_words(page: Any, captured: dict[int, list[list[Any]]]) -> list[list[Any]]:
    """``[[text, conf 0..1 or None], ...]`` for one page: the application's own ``PageContent.words`` when it
    has them, else what the capturing provider recorded, else nothing (native text layers have no words)."""
    own = getattr(page, "words", None)
    if own:
        return [[w.text, None if w.conf is None else round(float(w.conf), 4)] for w in own]
    return captured.get(page.page_number, []) if page.processing_method == "ocr" else []


def words_provider(base: type) -> tuple[Any, dict[int, list[list[Any]]]]:
    """A Tesseract provider that also records word confidences, for applications whose ``PageContent``
    has no ``words`` yet. The extra ``image_to_data`` call runs on the same preprocessed image."""
    captured: dict[int, list[list[Any]]] = {}

    class Capturing(base):  # type: ignore[misc, valid-type]
        async def extract_page(self, image_bytes: bytes, page_number: int = 1, language: str = "eng") -> Any:
            page = await super().extract_page(image_bytes, page_number, language)
            if not getattr(page, "words", None):
                import pytesseract

                data = pytesseract.image_to_data(
                    self._open_image(image_bytes), lang=language, output_type=pytesseract.Output.DICT
                )
                out = []
                for text, conf in zip(data.get("text", []), data.get("conf", []), strict=False):
                    with contextlib.suppress(TypeError, ValueError):
                        if str(text).strip() and float(conf) >= 0:
                            out.append([str(text), round(float(conf) / 100, 4)])
                captured[page_number] = out
            return page

    return Capturing(), captured


def ocr_one(doc: Rec, rendered: bool, words: bool = False) -> Rec:
    """Runs in a worker process: the application's OCR pipeline on one file."""
    logging.disable(logging.CRITICAL)
    from app.core.errors.extraction import ExtractionError
    from app.ocr.pipeline import OCRPipeline, average_confidence, merge_page_text
    from app.ocr.providers.tesseract import TesseractOCRProvider

    path = DATA / doc["file"]
    provider, captured = words_provider(TesseractOCRProvider) if words else (TesseractOCRProvider(), {})
    t0 = time.perf_counter()
    try:
        if rendered:
            import io

            import pypdfium2

            async def pages() -> list[Any]:
                out = []
                for n, page in enumerate(pypdfium2.PdfDocument(path), 1):
                    buf = io.BytesIO()
                    page.render(scale=200 / 72).to_pil().save(buf, format="PNG")
                    out.append(await provider.extract_page(buf.getvalue(), n))
                return out

            ps = asyncio.run(pages())
            text, conf = merge_page_text(ps), average_confidence(ps)
        else:
            c = asyncio.run(
                OCRPipeline(ocr_provider=provider).process(
                    uuid.uuid4(), path.read_bytes(), path.suffix, MIME[path.suffix]
                )
            )
            ps, text, conf = c.pages, c.text, c.average_confidence
        res: Rec = {
            "text": text,
            "confidence": conf,
            "pages": len(ps),
            "methods": Counter(p.processing_method for p in ps),
        }
        if words:
            res["words"] = [page_words(p, captured) for p in ps]
    except ExtractionError as exc:
        res = {"error_code": str(exc.error_code)}
    except Exception as exc:  # an untyped error is a finding, not a harness failure
        res = {"error_code": f"UNTYPED:{type(exc).__name__}", "detail": str(exc)[:200]}
    return {"id": doc["id"], "seconds": round(time.perf_counter() - t0, 2), **res}


def has_scanned_text_layer(path: Path) -> bool:
    """A PDF page that is a scan with an embedded text layer: the application reads those with Tesseract too."""
    import pdfplumber

    from app.ocr.providers.pdf import IMAGE_BACKED_COVERAGE, image_coverage

    with pdfplumber.open(path) as pdf:
        return any(image_coverage(page) >= IMAGE_BACKED_COVERAGE for page in pdf.pages)


def needs_ocr_pages(doc: Rec) -> bool:
    """Only pages Tesseract reads have word confidences; born-digital text layers would just be copied.

    The plain cache may predate the second read of scanned pages and call them ``native_pdf``, so PDFs
    without a Tesseract page are checked themselves (or kept when the file still has to be downloaded).
    """
    r = read_ocr("ocr", doc["id"])
    if r is None or {"ocr", "native_pdf_scanned"} & set(r.get("methods") or {}):
        return True
    path = DATA / doc["file"]
    return path.suffix == ".pdf" and (not path.exists() or has_scanned_text_layer(path))


def run_ocr(docs: list[Rec], rendered: bool, workers: int, budget: float | None, words: bool = False) -> None:
    out = RUNS / ("ocr-rendered" if rendered else "ocr-words" if words else "ocr")
    out.mkdir(parents=True, exist_ok=True)
    todo = [d for d in docs if not (out / f"{d['id']}.json").exists()]
    if rendered:  # only scans whose embedded text layer the application trusted
        todo = [d for d in todo if d["source"] == "UCSF IDL" or d["id"].startswith("idl-")]
    if words:
        print("looking for scanned pages (takes several minutes: long PDFs are parsed page by page)", flush=True)
        todo = [d for d in todo if needs_ocr_pages(d)]
    missing = [d["id"] for d in todo if not (DATA / d["file"]).exists()]
    if missing:
        absent = set(missing)
        types = ",".join(sorted({d["document_type"] for d in todo if d["id"] in absent}))
        print(
            f"{len(missing)} of {len(todo)} files are not in {DATA}; download them first:\n"
            f"  python evals/realworld/build.py --only {types}",
            flush=True,
        )
        todo = [d for d in todo if d["id"] not in absent]
    random.Random(0).shuffle(todo)
    deadline = time.monotonic() + budget if budget else None
    print(f"{len(todo)} documents to OCR", flush=True)
    with ProcessPoolExecutor(workers) as ex:
        queue = iter(todo)
        running = {ex.submit(ocr_one, d, rendered, words) for d, _ in zip(queue, range(workers * 2), strict=False)}
        while running:
            for f in as_completed(running):
                running.discard(f)
                r = f.result()
                (out / f"{r['id']}.json").write_text(json.dumps(r, ensure_ascii=False), encoding="utf-8")
                if (deadline is None or time.monotonic() < deadline) and (d := next(queue, None)):
                    running.add(ex.submit(ocr_one, d, rendered, words))
                break


def read_ocr(name: str, doc_id: str) -> Rec | None:
    p = RUNS / name / f"{doc_id}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def read_ocr_best(doc_id: str) -> Rec | None:
    """The OCR record with word confidences when ``ocr --words`` has produced one, else the plain one."""
    return read_ocr("ocr-words", doc_id) or read_ocr("ocr", doc_id)


# --------------------------------------------------------------------------- offline analysis


def labels(doc: Rec) -> dict[str, Any]:
    """Labelled scalar values under their schema names, plus list members, for grounding."""
    out = {}
    for k, v in doc["truth"].items():
        if v in (None, "", []) or k in UNSCORED or k in ("abstract", "consumption", "statement_period"):
            continue
        for i, item in enumerate(v if isinstance(v, list) else [v]):
            out[f"{k}#{i}" if isinstance(v, list) else k] = item
    return out


def gate_accepts(name: str, value: Any, text: str, norm: str, century_blind: bool = False) -> bool:
    """The application's own check. Two-digit years on the page are not held against it."""
    base = name.split("#")[0]
    if ground_value(base, value, text, norm):
        return True
    return century_blind and is_date(base) and f"{date.fromisoformat(value):%d.%m.%y}" in text


def readable(name: str, value: Any, text: str, norm: str) -> bool:
    """Tolerant search: could a careful reader find this value in the extracted text?"""
    if is_date(name.split("#")[0]):
        d = date.fromisoformat(value)
        sep, year = r"\s*[-/., ]\s*", rf"(?:{d.year}|{d.year % 100:02d})(?!\d)"
        day, month = rf"0?{d.day}", rf"0?{d.month}"
        word = rf"{d:%b}[a-z]*\.?"
        ordinal = rf"{day}\s*(?:st|nd|rd|th)?"
        forms = [
            rf"(?<!\d){day}{sep}{month}{sep}{year}",
            rf"(?<!\d){month}{sep}{day}{sep}{year}",
            rf"(?<!\d){d.year}{sep}{month}{sep}{day}(?!\d)",
            rf"{word}\s*{ordinal}\s*,?\s*{year}",
            rf"(?<!\d){ordinal}\s*(?:day\s+of\s+)?{word}\s*,?\s*{year}",
        ]
        return any(re.search(f, text, re.I) for f in forms)
    if isinstance(value, (int, float)):
        whole, cents = f"{value:.2f}".split(".")
        digits = r"\s?[.,]?\s?".join(whole)
        tail = r"(?!\d)" if cents == "00" else rf"\s?[.,]\s?{cents}(?!\d)"
        return bool(re.search(rf"(?<!\d){digits}{tail}", text))
    if name.split("#")[0] in ID_FIELDS:
        return alnum(value) in alnum(text)
    words = set(norm.split())
    return all(
        w in norm or any(fuzz.ratio(w, x) >= 80 for x in words)
        for w in normalise_text(str(value)).split()
        if len(w) > 2
    )


def corrupt(name: str, value: Any, rng: random.Random, pool: list[Any]) -> dict[str, Any]:
    """Two plausible model errors: one digit misread, and a value taken from another document."""
    out: dict[str, Any] = {}
    others = [p for p in pool if alnum(p) != alnum(value)]
    if others:
        out["other_document"] = rng.choice(others)
    if is_date(name):
        d = date.fromisoformat(value)
        out["one_digit"] = d.replace(day=d.day % 28 + 1).isoformat()
    elif isinstance(value, float) or any(c.isdigit() for c in str(value)):
        s = f"{value:.2f}" if isinstance(value, float) else str(value)
        i = rng.choice([j for j, c in enumerate(s) if c.isdigit()])
        s = s[:i] + str((int(s[i]) + rng.randint(1, 8)) % 10) + s[i + 1 :]
        out["one_digit"] = float(s) if isinstance(value, float) else s
    return out


def offline(docs: list[Rec], variant: str) -> Rec:
    rng = random.Random(7)
    pools: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for d in docs:
        for k, v in labels(d).items():
            pools[(d["document_type"], k.split("#")[0])].append(v)
    by_type: dict[str, Any] = {}
    gate: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    gate_field: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for t in sorted({d["document_type"] for d in docs}):
        group = [(d, r) for d in docs if d["document_type"] == t and (r := read_ocr(variant, d["id"]))]
        if not group:
            continue
        hits: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])  # readable, readable and accepted, labelled
        all_req = [0, 0, 0]
        errors: Counter[str] = Counter()
        conf, lat, garbled = [], [], 0
        for d, r in group:
            if "error_code" in r:
                errors[r["error_code"]] += 1
            text = r.get("text", "")
            norm = normalise_text(text)
            blind = bool(d.get("two_digit_years"))
            lat.append(r["seconds"])
            if r.get("confidence") is not None:
                conf.append(r["confidence"])
            found, accepted = {}, {}
            for k, v in labels(d).items():
                base = k.split("#")[0]
                accepted[k] = bool(text) and gate_accepts(k, v, text, norm, blind)
                found[k] = accepted[k] or (bool(text) and readable(k, v, text, norm))
                hits[base][0] += found[k]
                hits[base][1] += accepted[k]
                hits[base][2] += 1
                if text and "#" not in k:
                    for kind, bad in corrupt(base, v, rng, pools[(t, base)]).items():
                        ok = ground_value(base, bad, text, norm) is True
                        for g, key in ((gate, kind), (gate_field, f"{base}:{kind}")):
                            g[key][0] += ok
                            g[key][1] += 1
            req = [found[k] for k in REQUIRED_FIELDS[t] if k in found]
            if req:
                all_req[0] += all(req)
                all_req[1] += all(accepted[k] for k in REQUIRED_FIELDS[t] if k in accepted)
                all_req[2] += 1
            garbled += bool(r.get("confidence") == 1.0 and req and not all(req))
        n, seen = sum(h[2] for h in hits.values()), sum(h[0] for h in hits.values())
        by_type[t] = {
            "documents": len(group),
            "ocr_errors": dict(errors),
            "labelled_values": n,
            "values_readable": round(seen / n, 4) if n else None,
            "readable_values_accepted_by_gate": round(sum(h[1] for h in hits.values()) / seen, 4) if seen else None,
            "docs_with_labelled_required_fields": all_req[2],
            "docs_required_readable": all_req[0],
            "docs_required_readable_and_accepted": all_req[1],
            "fields_readable_accepted_labelled": {k: h for k, h in hits.items()},
            "ocr_confidence_median": statistics.median(conf) if conf else None,
            "confidence_1.0_but_required_value_missing": garbled,
            "seconds_median": statistics.median(lat),
            "seconds_max": max(lat),
        }

    def rate(g: dict[str, list[int]]) -> Rec:
        return {k: {"accepted": v[0], "tested": v[1], "rate": round(v[0] / v[1], 4)} for k, v in sorted(g.items())}

    return {
        "variant": variant,
        "by_type": by_type,
        "gate_wrong_value_accepted": rate(gate),
        "gate_by_field": rate(gate_field),
    }


# --------------------------------------------------------------------------- live


@dataclass(frozen=True)
class Plan:
    """A model's free-tier limits (per Google project, read from public reports on 2026-12-25)."""

    model: str
    chunk: int  # documents a day; below ``per_day`` so that failed requests can be repeated
    per_day: int
    delay: float  # seconds between requests, from the requests-per-minute limit


PLANS = {
    "flash": Plan("gemini-3.8-flash", 18, 20, 13.0),  # 5 a minute, 20 a day
    "flash-lite": Plan("gemini-3.5-flash-lite", 330, 500, 7.0),  # 10 a minute, 500 a day
}
#: Local models through Ollama: no quota, so one run takes the next 50 documents (types evenly mixed).
#: Each model gets its own plan, chunk file and recordings, e.g. ``ollama-qwen3.5-4b``.
OLLAMA_DEFAULT_MODEL = "qwen3.5:4b"


def register_ollama(model: str) -> str:
    name = "ollama-" + re.sub(r"[^a-z0-9.]+", "-", model.lower()).strip("-")
    PLANS[name] = Plan(model, 50, 10**9, 0.0)
    return name


for _sidecar in sorted((HERE / "chunks").glob("ollama-*.model")):
    register_ollama(_sidecar.read_text(encoding="utf-8").strip())

#: Both models allow 250,000 input tokens a minute; stay below it.
TOKENS_PER_MINUTE = 200_000
#: Worth another request; any other error is the final answer for that document.
TRANSIENT = {"LLM_UNAVAILABLE", "LLM_TIMEOUT"}
STOP = {
    "LLM_RATE_LIMITED": "Google's quota is used up. It resets at midnight Pacific time (13:00 in Pakistan in winter)",
    "LLM_NOT_CONFIGURED": "GEMINI_API_KEY is not set in .env",
    "LLM_AUTH_FAILED": "Google rejected GEMINI_API_KEY in .env",
    "LLM_MODEL_NOT_FOUND": "this model does not exist (any more)",
}
MAX_ATTEMPTS = 4
#: Seconds to wait between tries while the internet is down (about 30 minutes in all, then the run stops).
OFFLINE_WAITS = (10, 20, 30, *[60] * 29)


def chunk_file(plan: str) -> Path:
    return HERE / "chunks" / f"{plan}.csv"


def evenly_mixed(docs: list[Rec]) -> list[Rec]:
    """Spread every type evenly over the list, so each chunk is a small sample of the whole set."""
    groups = defaultdict(list)
    for d in sorted(docs, key=lambda d: (d["document_type"], d["sha256"])):
        groups[d["document_type"]].append(d)
    placed = [(i / len(g), t, d) for t, g in groups.items() for i, d in enumerate(g)]
    return [d for _, _, d in sorted(placed, key=lambda p: p[:2])]


def write_chunks(docs: list[Rec], only: list[str] | None = None) -> None:
    """Fix the daily chunks. Documents without any extracted text never reach Gemini, so they get no slot."""
    sendable = [d for d in docs if (read_ocr("ocr", d["id"]) or {}).get("text")]
    for name, plan in PLANS.items():
        if only and name not in only:
            continue
        rows = ["chunk,document_type,id,approx_input_tokens"]
        for i, d in enumerate(evenly_mixed(sendable)):
            tokens = len((read_ocr("ocr", d["id"]) or {})["text"]) // 4
            rows.append(f"{i // plan.chunk + 1},{d['document_type']},{d['id']},{tokens}")
        chunk_file(name).parent.mkdir(exist_ok=True)
        chunk_file(name).write_text("\n".join(rows) + "\n", encoding="utf-8")
        if name.startswith("ollama-"):
            chunk_file(name).with_suffix(".model").write_text(plan.model + "\n", encoding="utf-8")
        print(f"{name}: {len(rows) - 1} documents in {(len(rows) - 2) // plan.chunk + 1} daily chunks of {plan.chunk}")


def read_chunks(plan: str) -> list[tuple[int, str]]:
    lines = chunk_file(plan).read_text(encoding="utf-8").splitlines()[1:]
    return [(int(c), i) for c, _, i, _ in (line.split(",") for line in lines)]


def recording(plan: str, doc_id: str) -> Rec | None:
    p = RUNS / "live" / plan / f"{doc_id}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def is_done(rec: Rec | None) -> bool:
    if rec is None or rec.get("error_code") in STOP:
        return False
    return rec.get("error_code") not in TRANSIENT or rec.get("attempts", 1) >= MAX_ATTEMPTS


def todays_ids(plan: str, chunk: int | None) -> list[str]:
    """Unanswered documents of one chunk, or the next chunk's worth in order (leftovers come first)."""
    waiting = [(c, i) for c, i in read_chunks(plan) if not is_done(recording(plan, i))]
    if chunk is not None:
        return [i for c, i in waiting if c == chunk]
    return [i for _, i in waiting[: PLANS[plan].chunk]]


def never_sent(exc: BaseException) -> bool:
    """The connection to the model's server failed, so the request used no quota and says nothing about it."""
    return isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout))


async def run_live(
    docs: list[Rec], plan: str, chunk: int | None = None, provider: Any = None, wait: bool = True
) -> int:
    """Send one day's documents to Gemini. Returns the number of requests used."""
    from app.ai.prompt_builder import PromptBuilder
    from app.core.errors.extraction import ExtractionError

    limits = PLANS[plan]
    if provider is None:
        from app.ai.providers.gemini import GeminiProvider

        provider = GeminiProvider(default_model_name=limits.model)
    out = RUNS / "live" / plan
    out.mkdir(parents=True, exist_ok=True)
    by_id = {d["id"]: d for d in docs}
    queue = deque(i for i in todays_ids(plan, chunk) if i in by_id)
    total, sent, answered, offline_tries = len(queue), 0, 0, 0
    recent: deque[tuple[float, int]] = deque()  # (time, input tokens) of the last minute
    print(f"{total} documents for {limits.model}", flush=True)
    while queue and sent < limits.per_day:
        doc_id = queue.popleft()
        d, ocr = by_id[doc_id], read_ocr("ocr", doc_id)
        if not ocr or not ocr.get("text"):
            continue
        tokens = len(ocr["text"]) // 4
        if wait and sent:
            await asyncio.sleep(limits.delay)
            while recent and sum(n for _, n in recent) + tokens > TOKENS_PER_MINUTE:
                await asyncio.sleep(max(0.0, 60 - (time.monotonic() - recent[0][0])))
                recent.popleft()
            while recent and time.monotonic() - recent[0][0] > 60:
                recent.popleft()
        recent.append((time.monotonic(), tokens))
        sent += 1
        t, b, t0 = d["document_type"], PromptBuilder.new_boundary(), time.perf_counter()
        rec: Rec = {
            "id": doc_id,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "model": limits.model,
            "attempts": (recording(plan, doc_id) or {}).get("attempts", 0) + 1,
        }
        try:
            r = await provider.generate_json(
                PromptBuilder.build_prompt(ocr["text"], t, b),
                PromptBuilder.get_json_schema(t),
                PromptBuilder.build_system_instruction(t, b),
                limits.model,
            )
            rec |= {
                "raw_text": r.raw_text,
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "cost_usd": provider.calculate_cost(r.input_tokens, r.output_tokens, limits.model),
            }
        except ExtractionError as exc:
            if never_sent(exc) and not plan.startswith("ollama-"):
                sent -= 1
                recent.pop()
                queue.appendleft(doc_id)
                if offline_tries == len(OFFLINE_WAITS):
                    print("stopped: no internet for 30 minutes; run this again when it is back", flush=True)
                    break
                if offline_tries == 0:
                    print("no connection to Google; waiting for the internet to come back ...", flush=True)
                await asyncio.sleep(OFFLINE_WAITS[offline_tries] if wait else 0)
                offline_tries += 1
                continue
            rec["error_code"] = str(exc.error_code)
            rec["error_message"] = exc.message
        offline_tries = 0
        rec["seconds"] = round(time.perf_counter() - t0, 2)
        if rec.get("error_code") in STOP:  # nothing was learned about this document
            local = plan.startswith("ollama-")
            print(f"stopped: {rec['error_message'] if local else STOP[rec['error_code']]}", flush=True)
            break
        (out / f"{doc_id}.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        answered += is_done(rec)
        print(f"{answered}/{total} {t:16} {doc_id}: {rec.get('error_code', 'ok')} {rec['seconds']}s", flush=True)
        if not is_done(rec):
            queue.append(doc_id)
    left = sum(not is_done(recording(plan, i)) for _, i in read_chunks(plan))
    unit = "runs" if plan.startswith("ollama-") else "days"
    print(f"{sent} requests used; {left} documents left, about {-(-left // limits.chunk)} more {unit}", flush=True)
    return sent


def print_status() -> None:
    for plan in PLANS:
        if not chunk_file(plan).exists():
            continue
        chunks: dict[int, list[bool]] = defaultdict(list)
        for c, i in read_chunks(plan):
            chunks[c].append(is_done(recording(plan, i)))
        done = [c for c, v in chunks.items() if all(v)]
        part = [f"{c} ({sum(v)}/{len(v)})" for c, v in chunks.items() if any(v) and not all(v)]
        answered = sum(sum(v) for v in chunks.values())
        print(f"{plan} ({PLANS[plan].model}): {len(done)} of {len(chunks)} chunks done, {answered} documents answered")
        if part:
            print("  in progress:", ", ".join(part))


def load_gate(name: str = "app") -> Any:
    """``app``: the application's current gate. ``v1``: the frozen copy in ``gate_v1.py``."""
    return importlib.import_module("app.ai.confidence" if name == "app" else "evals.realworld.gate_v1")


def ocr_words_arg(gate: Any, ocr: Rec) -> dict[str, Any]:
    """``ocr_words=[OCRWord, ...]`` when the cache has word confidences and the gate can use them."""
    if not ocr.get("words") or "ocr_words" not in inspect.signature(gate.assess).parameters:
        return {}
    try:
        from app.ocr.schemas import OCRWord  # type: ignore[attr-defined]
    except ImportError:
        return {}
    return {"ocr_words": [OCRWord(text=t, conf=c) for page in ocr["words"] for t, c in page]}


def score_live(docs: list[Rec], plan: str, gate: Any = None) -> Rec:
    from app.ai.exceptions import AIValidationException
    from app.ai.validator import AIValidator

    gate = gate or load_gate("app")
    rows, errors = [], Counter[str]()
    for d in docs:
        r, ocr, t = recording(plan, d["id"]), read_ocr_best(d["id"]), d["document_type"]
        if r is None:
            continue
        if "raw_text" not in r or not ocr:
            errors[r.get("error_code", "?")] += 1
            continue
        try:
            out = AIValidator.validate(json.loads(r["raw_text"]), t)
        except (AIValidationException, json.JSONDecodeError):
            errors["INVALID_OUTPUT"] += 1
            continue
        report = gate.assess(t, out, ocr["text"], ocr.get("confidence"), THRESHOLD, **ocr_words_arg(gate, ocr))
        fields = {
            k: s
            for k, v in d["truth"].items()
            if (s := score_field(k, v, out, bool(d.get("two_digit_years")))) is not None
        }
        rows.append(
            {
                "id": d["id"],
                "type": t,
                "provenance": d["provenance"],
                "status": gate.routing_status(report, THRESHOLD).value,
                "score": report.score,
                "fields": fields,
                "seconds": r["seconds"],
                "cost_usd": r.get("cost_usd"),
                "wrong_required": [k for k in REQUIRED_FIELDS[t] if fields.get(k) == 0.0],
                "missing": report.required_missing,
                "ungrounded": report.required_ungrounded,
                "failed_checks": [c.name for c in report.failed_checks],
                "answered_where_label_is_null": [
                    k for k, v in d["truth"].items() if v in (None, "") and out.get(k) not in (None, "")
                ],
            }
        )

    def summary(rs: list[Rec]) -> Rec:
        vals = [v for r in rs for v in r["fields"].values()]
        acc = [r for r in rs if r["status"] == "COMPLETED"]
        return {
            "documents": len(rs),
            "field_accuracy": round(sum(vals) / len(vals), 4) if vals else None,
            "fields_scored": len(vals),
            "auto_accepted": len(acc),
            "auto_accepted_with_wrong_required": [r["id"] for r in acc if r["wrong_required"]],
            "needs_review_though_all_labels_correct": sum(
                r["status"] != "COMPLETED" and bool(r["fields"]) and min(r["fields"].values()) == 1 for r in rs
            ),
            "answered_where_label_is_null": [r["id"] for r in rs if r.get("answered_where_label_is_null")],
        }

    return {
        "overall": summary(rows),
        "by_type": {t: summary([r for r in rows if r["type"] == t]) for t in sorted({r["type"] for r in rows})},
        "by_provenance": {
            p: summary([r for r in rows if r["provenance"] == p]) for p in sorted({r["provenance"] for r in rows})
        },
        "errors": dict(errors),
        "cost_usd": round(sum(r["cost_usd"] or 0 for r in rows), 4),
        "documents": rows,
    }


def compare_row(rows: list[Rec]) -> Rec:
    acc = [r for r in rows if r["status"] == "COMPLETED"]
    req_ok = [
        r
        for r in rows
        if r["status"] != "COMPLETED"
        and not r["wrong_required"]
        and any(k in r["fields"] for k in REQUIRED_FIELDS[r["type"]])
    ]
    fa = [r["id"] for r in acc if r["wrong_required"]]
    return {
        "docs": len(rows),
        "auto_accepted": len(acc),
        "false_accepts": len(fa),
        "false_accept_rate": round(len(fa) / len(acc), 4) if acc else None,
        "needless_reviews": len(req_ok),
        "false_accept_ids": fa,
    }


def gate_compare(docs: list[Rec], plan: str, gates: tuple[str, ...] = ("v1", "app")) -> Rec:
    """Score the same recordings with each gate. Chunk 1 tuned the rules (dev); later chunks are holdout."""
    chunk_of = dict((i, c) for c, i in read_chunks(plan)) if chunk_file(plan).exists() else {}
    out: Rec = {}
    for g in gates:
        rows = score_live(docs, plan, load_gate(g))["documents"]
        splits = {
            "all": rows,
            "dev": [r for r in rows if chunk_of.get(r["id"], 1) == 1],
            "holdout": [r for r in rows if chunk_of.get(r["id"], 1) != 1],
        }
        out[g] = {k: compare_row(v) for k, v in splits.items()}
    return out


def print_gate_compare(result: Rec) -> None:
    cols = ("docs", "auto_accepted", "false_accepts", "false_accept_rate", "needless_reviews")
    print(f"{'gate':6} {'split':8} " + " ".join(f"{c:>17}" for c in cols))
    for g, splits in result.items():
        for split, row in splits.items():
            rate = row["false_accept_rate"]
            vals = [row[c] if c != "false_accept_rate" else ("-" if rate is None else f"{rate:.1%}") for c in cols]
            print(f"{g:6} {split:8} " + " ".join(f"{v!s:>17}" for v in vals))
    last = list(result)[-1]
    print(f"\nfalse accepts, gate {last}: {', '.join(result[last]['all']['false_accept_ids']) or 'none'}")


# --------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["ocr", "chunks", "live", "status", "report", "gate-compare"])
    ap.add_argument("--types", help="comma-separated document types (default: all)")
    ap.add_argument("--rendered", action="store_true", help="ocr: ignore embedded text layers of archive scans")
    ap.add_argument(
        "--words", action="store_true", help="ocr: OCR scanned pages again, keeping word confidences (runs/ocr-words)"
    )
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--budget", type=float, help="ocr: stop starting new documents after this many seconds")
    ap.add_argument("--plan", choices=[*PLANS, "ollama"], default="flash", help="live: model and its free-tier limits")
    ap.add_argument(
        "--model", help=f"live --plan ollama: local model tag (default $OLLAMA_MODEL or {OLLAMA_DEFAULT_MODEL})"
    )
    ap.add_argument("--chunk", type=int, help="live: run this chunk instead of the next unfinished documents")
    ap.add_argument(
        "--out", type=Path, default=HERE.parent / "reports" / f"realworld-{datetime.now(UTC):%Y-%m-%d}.json"
    )
    a = ap.parse_args(argv)
    docs = [d for d in load() if not a.types or d["document_type"] in a.types.split(",")]
    if a.mode == "ocr":
        run_ocr(docs, a.rendered, a.workers, a.budget, a.words)
    elif a.mode == "live" and (a.plan == "ollama" or a.plan.startswith("ollama-")):
        from evals.realworld.ollama_provider import OllamaProvider

        plan = a.plan
        if plan == "ollama":
            plan = register_ollama(a.model or os.environ.get("OLLAMA_MODEL") or OLLAMA_DEFAULT_MODEL)
        if not chunk_file(plan).exists():
            write_chunks(load(), only=[plan])
        provider = OllamaProvider(model=PLANS[plan].model)
        print(f"Ollama at {provider.base_url}, num_ctx={provider.num_ctx}, think={provider.think}", flush=True)
        asyncio.run(run_live(docs, plan, a.chunk, provider=provider, wait=False))
    elif a.mode == "live":
        asyncio.run(run_live(docs, a.plan, a.chunk))
    elif a.mode == "chunks":
        write_chunks(docs)
    elif a.mode == "status":
        print_status()
    elif a.mode == "gate-compare":
        plan = "flash-lite" if a.plan == "flash" and not (RUNS / "live" / "flash").exists() else a.plan
        print_gate_compare(gate_compare(docs, plan))
    else:
        report: Rec = {
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "documents": len(docs),
            "offline": offline(docs, "ocr"),
        }
        if (RUNS / "ocr-rendered").exists():
            arch = [d for d in docs if read_ocr("ocr-rendered", d["id"])]
            report["archive_scans_embedded_layer"] = offline(arch, "ocr")
            report["archive_scans_rendered_ocr"] = offline(arch, "ocr-rendered")
        report["live"] = {PLANS[p].model: score_live(docs, p) for p in PLANS if (RUNS / "live" / p).exists()}
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps({k: v for k, v in report["offline"]["by_type"].items()}, indent=1)[:200], f"\nreport: {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
