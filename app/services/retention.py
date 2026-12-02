"""Demo data retention: delete uploads and everything derived from them after DEMO_RETENTION_HOURS.

Removes the stored file, the document row and its OCR pages, extractions, jobs and review events.
User accounts are kept. Run periodically by the Celery beat schedule when DEMO_MODE is on.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import logger
from app.models.ai_extraction import AIExtraction
from app.models.document import Document
from app.models.review_event import ReviewEvent
from app.storage.base import StorageProvider


async def purge_expired_documents(
    db: AsyncSession, storage: StorageProvider, retention_hours: int, now: datetime | None = None
) -> int:
    """Delete documents created more than ``retention_hours`` ago. Returns how many were deleted."""
    cutoff = (now or datetime.now(UTC)) - timedelta(hours=retention_hours)
    expired = list((await db.execute(select(Document).where(Document.created_at < cutoff))).scalars())
    for doc in expired:
        try:
            await storage.delete(doc.relative_path)
        except Exception:  # a missing or unreachable file must not keep the record alive
            logger.exception("Retention: could not delete stored file for document %s", doc.id)
        # Review events cascade only at the database level (not enforced by SQLite by default).
        extraction_ids = select(AIExtraction.id).where(AIExtraction.document_id == doc.id)
        await db.execute(delete(ReviewEvent).where(ReviewEvent.extraction_id.in_(extraction_ids)))
        await db.delete(doc)  # ORM cascade: OCR pages, extractions, jobs
    await db.commit()
    if expired:
        logger.info("Retention: deleted %d document(s) older than %d h", len(expired), retention_hours)
    return len(expired)
