"""
OCR & Extraction Output Schemas.
Defines standardized page-level and document-level extracted text data objects.
"""

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class OCRWord(BaseModel):
    """One recognised word and the engine's confidence in it (internal; never returned by the API)."""

    text: str
    conf: float | None = Field(None, description="Word confidence 0.0 to 1.0; null when the engine gave none")


class PageContent(BaseModel):
    """Extracted text payload for a single document page."""

    model_config = ConfigDict(from_attributes=True)

    page_number: int = Field(..., description="1-based page index")
    text: str = Field(..., description="Extracted plain text content")
    confidence: float | None = Field(
        ..., description="Mean OCR word confidence (0.0 to 1.0); null when the engine reported none"
    )
    processing_method: str = Field(
        ...,
        description="'native_pdf', 'native_pdf_scanned' (embedded text over a scanned image, re-read by OCR), "
        "'native_txt' or 'ocr'",
    )
    words: list[OCRWord] = Field(
        default_factory=list,
        exclude=True,
        description="Recognised words with confidences (OCR pages only; empty for native text). Internal.",
    )


class DocumentContent(BaseModel):
    """Standardized aggregated extracted text output for a document."""

    model_config = ConfigDict(from_attributes=True)

    document_id: UUID = Field(..., description="ID of extracted document")
    page_count: int = Field(..., description="Total pages processed")
    text: str = Field(..., description="Aggregated full document text")
    pages: list[PageContent] = Field(default_factory=list, description="Per-page extracted text breakdown")
    average_confidence: float | None = Field(
        ..., description="Mean page confidence over pages that reported one; null if none did"
    )

    @property
    def words(self) -> list[OCRWord]:
        """All pages' OCR words in reading order (empty when every page was native text)."""
        return [w for p in self.pages for w in p.words]


def encode_words(words: list[OCRWord]) -> list[list[Any]] | None:
    """Compact storage form ``[[text, conf 0..100 or null], ...]``; ``None`` when there are no words."""
    if not words:
        return None
    return [[w.text, None if w.conf is None else round(w.conf * 100)] for w in words]


def decode_words(stored: Any) -> list[OCRWord]:
    """Inverse of :func:`encode_words`; tolerant of ``None`` and malformed rows (they are skipped)."""
    if not isinstance(stored, list):
        return []
    words: list[OCRWord] = []
    for row in stored:
        if not isinstance(row, (list, tuple)) or len(row) != 2 or not isinstance(row[0], str):
            continue
        conf = row[1]
        if isinstance(conf, bool) or (conf is not None and not isinstance(conf, (int, float))):
            continue
        words.append(OCRWord(text=row[0], conf=None if conf is None else max(0.0, min(1.0, conf / 100.0))))
    return words
