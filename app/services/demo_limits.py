"""Daily extraction caps for a public demo (``DEMO_MODE``).

Each extraction that will call the model is charged once, against a per-user and a global
counter. Counters live in Redis (shared by every API process), or in process memory when Redis is
unreachable. They use fixed 24-hour windows, so they reset at midnight UTC.
"""

from __future__ import annotations

import uuid

from app.core.config import settings
from app.core.errors.extraction import ErrorCode, ExtractionError
from app.core.logging import logger
from app.middleware.rate_limit import Limit, rate_limiter

DAY_SECONDS = 86_400


async def charge_demo_extraction(user_id: uuid.UUID) -> None:
    """Count one extraction for ``user_id``; raise DEMO_LIMIT_REACHED (429) when a cap is hit.

    A no-op unless DEMO_MODE is on. The global cap is checked first, so a user who is refused
    because the demo as a whole is exhausted does not also lose part of their own allowance.
    """
    if not settings.DEMO_MODE:
        return
    checks = (
        ("demo:total", settings.DEMO_DAILY_EXTRACTIONS_TOTAL, "total"),
        (f"demo:user:{user_id}", settings.DEMO_DAILY_EXTRACTIONS_PER_USER, "per-user"),
    )
    for key, cap, scope in checks:
        allowed, _remaining, reset_in = await rate_limiter.hit(key, Limit(cap, DAY_SECONDS))
        if not allowed:
            logger.warning("Demo %s daily extraction limit reached", scope)
            raise ExtractionError(ErrorCode.DEMO_LIMIT_REACHED, retry_after=float(reset_in))
