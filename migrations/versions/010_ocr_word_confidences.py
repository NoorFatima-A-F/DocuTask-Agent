"""OCR word confidences per extracted page

Revision ID: 010_ocr_word_confidences
Revises: 009_celery_jobs
Create Date: 2026-12-25 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "010_ocr_word_confidences"
down_revision: str | None = "009_celery_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # [[text, conf 0..100 | null], ...] per OCR page; null for native text and rows written before this revision.
    with op.batch_alter_table("extracted_texts") as batch:
        batch.add_column(sa.Column("words", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("extracted_texts") as batch:
        batch.drop_column("words")
