"""Second OCR read of scanned PDF pages that carry an embedded text layer (app/ocr/providers/pdf.py)."""

from __future__ import annotations

import io
from typing import Any

import pytest
from PIL import Image

from app.core.errors.extraction import ErrorCode, OCRError
from app.ocr.base import OCRProvider
from app.ocr.exceptions import CorruptedDocumentException
from app.ocr.providers import pdf as pdf_module
from app.ocr.providers.pdf import IMAGE_BACKED_COVERAGE, PDFProcessor, image_coverage
from app.ocr.schemas import OCRWord, PageContent

NATIVE = "INVOICE NO. AM96 total 1,234.00 from the embedded text layer"


class FakeOCR(OCRProvider):
    def __init__(self, fail: Exception | None = None) -> None:
        self.calls: list[int] = []
        self.fail = fail

    @property
    def provider_name(self) -> str:
        return "fake"

    def supports(self, file_extension_or_mime: str) -> bool:
        return True

    def is_available(self) -> bool:
        return True

    async def extract_page(self, image_bytes: bytes, page_number: int = 1, language: str = "eng") -> PageContent:
        assert image_bytes.startswith(b"\x89PNG")
        self.calls.append(page_number)
        if self.fail is not None:
            raise self.fail
        return PageContent(
            page_number=page_number,
            text="INVOICE NO. AM96 total 1,234.00 (OCR)",
            confidence=0.71,
            processing_method="ocr",
            words=[OCRWord(text="AM96", conf=0.93), OCRWord(text="1,234.00", conf=0.42)],
        )


class _Img:
    def __init__(self) -> None:
        self.original = Image.new("RGB", (20, 20), "white")


class FakePage:
    def __init__(self, text: str | None, images: list[dict[str, Any]], width: float = 600, height: float = 800) -> None:
        self.width, self.height, self.images, self._text = width, height, images, text
        self.rendered_at: list[int] = []

    def extract_text(self) -> str | None:
        return self._text

    def to_image(self, resolution: int) -> _Img:
        self.rendered_at.append(resolution)
        return _Img()


class FakePDF:
    def __init__(self, pages: list[FakePage]) -> None:
        self.pages = pages

    def __enter__(self) -> FakePDF:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def full_page_image(width: float = 600, height: float = 800) -> dict[str, Any]:
    return {"x0": 0, "x1": width, "top": 0, "bottom": height}


@pytest.fixture
def pdf_pages(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(*pages: FakePage) -> None:
        monkeypatch.setattr("app.ocr.providers.pdf.pdfplumber.open", lambda _stream: FakePDF(list(pages)))

    return install


# --------------------------------------------------------------------------- image_coverage


def test_coverage_full_page_image() -> None:
    assert image_coverage(FakePage("x", [full_page_image()])) == pytest.approx(1.0)


def test_coverage_uses_largest_single_image_and_clips_to_page() -> None:
    logo = {"x0": 10, "x1": 70, "top": 10, "bottom": 90}  # 1% of the page
    bleed = {"x0": -50, "x1": 650, "top": -20, "bottom": 600}  # clipped to 600 x 600 = 75%
    assert image_coverage(FakePage("x", [logo, bleed])) == pytest.approx(0.75)


def test_coverage_without_images_or_with_bad_geometry() -> None:
    assert image_coverage(FakePage("x", [])) == 0.0
    assert image_coverage(FakePage("x", [{"x0": "?"}])) == 0.0
    assert image_coverage(FakePage("x", [full_page_image()], width=0)) == 0.0
    assert image_coverage(object()) == 0.0


def test_coverage_of_a_real_image_only_pdf() -> None:
    import pdfplumber

    buf = io.BytesIO()
    Image.new("RGB", (300, 400), "white").save(buf, format="PDF")
    with pdfplumber.open(io.BytesIO(buf.getvalue())) as pdf:
        assert image_coverage(pdf.pages[0]) >= 0.99


# --------------------------------------------------------------------------- process_pdf


async def test_born_digital_page_is_unchanged(pdf_pages: Any) -> None:
    ocr = FakeOCR()
    logo = {"x0": 0, "x1": 100, "top": 0, "bottom": 100}
    pdf_pages(FakePage(NATIVE, [logo]))
    (page,) = await PDFProcessor(ocr).process_pdf(b"%PDF-fake")
    assert (page.processing_method, page.confidence, page.words, page.text) == ("native_pdf", 1.0, [], NATIVE)
    assert ocr.calls == []


async def test_scanned_page_with_text_layer_is_read_again(pdf_pages: Any) -> None:
    ocr = FakeOCR()
    page_obj = FakePage(NATIVE, [full_page_image()])
    pdf_pages(page_obj)
    (page,) = await PDFProcessor(ocr).process_pdf(b"%PDF-fake")
    assert page.processing_method == "native_pdf_scanned"
    assert page.text == NATIVE  # the extraction input stays the native text
    assert page.confidence == 0.71  # OCR's mean word confidence, not 1.0
    assert [w.text for w in page.words] == ["AM96", "1,234.00"]
    assert ocr.calls == [1]
    assert page_obj.rendered_at == [pdf_module.CROSS_READ_RESOLUTION]


async def test_threshold_boundary(pdf_pages: Any) -> None:
    below = {"x0": 0, "x1": 600, "top": 0, "bottom": 800 * IMAGE_BACKED_COVERAGE - 8}
    pdf_pages(FakePage(NATIVE, [below]), FakePage(NATIVE, [full_page_image()]))
    pages = await PDFProcessor(FakeOCR()).process_pdf(b"%PDF-fake")
    assert [p.processing_method for p in pages] == ["native_pdf", "native_pdf_scanned"]


@pytest.mark.parametrize(
    "failure",
    [OCRError(ErrorCode.OCR_FAILED), OCRError(ErrorCode.OCR_ENGINE_UNAVAILABLE), CorruptedDocumentException("bad")],
)
async def test_failed_second_read_keeps_text_but_vouches_for_nothing(pdf_pages: Any, failure: Exception) -> None:
    pdf_pages(FakePage(NATIVE, [full_page_image()]))
    (page,) = await PDFProcessor(FakeOCR(fail=failure)).process_pdf(b"%PDF-fake")
    assert (page.processing_method, page.text, page.confidence, page.words) == ("native_pdf_scanned", NATIVE, None, [])


async def test_page_without_text_still_falls_back_to_ocr(pdf_pages: Any) -> None:
    ocr = FakeOCR()
    page_obj = FakePage("   ", [full_page_image()])
    pdf_pages(page_obj)
    (page,) = await PDFProcessor(ocr).process_pdf(b"%PDF-fake")
    assert page.processing_method == "ocr" and page.confidence == 0.71
    assert page_obj.rendered_at == [pdf_module.OCR_FALLBACK_RESOLUTION]


async def test_fallback_ocr_errors_still_propagate(pdf_pages: Any) -> None:
    pdf_pages(FakePage(None, []))
    with pytest.raises(OCRError):
        await PDFProcessor(FakeOCR(fail=OCRError(ErrorCode.OCR_FAILED))).process_pdf(b"%PDF-fake")


async def test_mixed_document(pdf_pages: Any) -> None:
    ocr = FakeOCR()
    pdf_pages(FakePage(NATIVE, []), FakePage(NATIVE, [full_page_image()]), FakePage("", []))
    pages = await PDFProcessor(ocr).process_pdf(b"%PDF-fake")
    assert [p.processing_method for p in pages] == ["native_pdf", "native_pdf_scanned", "ocr"]
    assert ocr.calls == [2, 3]
