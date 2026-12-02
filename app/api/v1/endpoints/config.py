"""Public, read-only client configuration (no secrets): lets the UI show demo limits."""

from fastapi import APIRouter
from pydantic import BaseModel

from app.core.config import settings

router = APIRouter(tags=["Configuration"])


class ClientConfig(BaseModel):
    demo_mode: bool
    max_upload_mb: int
    demo_daily_extractions_per_user: int | None = None
    demo_daily_extractions_total: int | None = None
    demo_retention_hours: int | None = None


@router.get("/config", response_model=ClientConfig, summary="Public client configuration")
def client_config() -> ClientConfig:
    if not settings.DEMO_MODE:
        return ClientConfig(demo_mode=False, max_upload_mb=settings.max_upload_mb)
    return ClientConfig(
        demo_mode=True,
        max_upload_mb=settings.max_upload_mb,
        demo_daily_extractions_per_user=settings.DEMO_DAILY_EXTRACTIONS_PER_USER,
        demo_daily_extractions_total=settings.DEMO_DAILY_EXTRACTIONS_TOTAL,
        demo_retention_hours=settings.DEMO_RETENTION_HOURS,
    )
