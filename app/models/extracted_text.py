"""
ExtractedText SQLAlchemy ORM Model.
Stores page-level extracted text, confidence metrics, OCR word confidences and extraction methodology.
"""

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, UUIDMixin

if TYPE_CHECKING:
    from app.models.document import Document


class ExtractedText(Base, UUIDMixin):
    """ExtractedText database entity representation."""

    __tablename__ = "extracted_texts"

    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), index=True, nullable=False
    )
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    processing_method: Mapped[str] = mapped_column(String(50), nullable=False)
    # OCR words with confidences, compact form [[text, conf 0..100 | null], ...]; null for native text.
    words: Mapped[list[list[Any]] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )

    # Relationship
    document: Mapped["Document"] = relationship("Document", back_populates="extracted_pages")

    def __repr__(self) -> str:
        return f"<ExtractedText(id={self.id}, page={self.page_number}, method='{self.processing_method}')>"
