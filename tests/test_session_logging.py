"""get_db rolls back on every exception but logs only database or unexpected errors.

Expected outcomes (LLM_NOT_CONFIGURED 503, 404, 401 ...) are logged once by the exception
handlers; logging them again here as "Database session error" buried real database faults.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors.extraction import ErrorCode, LLMError
from app.core.exceptions import ResourceNotFoundException
from app.database.session import get_db


async def _raise_inside_session(exc: BaseException) -> None:
    gen = get_db()
    await gen.__anext__()
    with pytest.raises(type(exc)):
        await gen.athrow(exc)


@pytest.mark.parametrize(
    "exc",
    [
        LLMError(ErrorCode.LLM_NOT_CONFIGURED),
        ResourceNotFoundException("Document not found"),
        HTTPException(status_code=401, detail="Not authenticated"),
    ],
    ids=["llm-not-configured-503", "not-found-404", "http-401"],
)
async def test_expected_errors_are_not_logged_as_database_errors(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture, exc: BaseException
) -> None:
    with caplog.at_level("DEBUG"):
        await _raise_inside_session(exc)
    assert "Database session error" not in caplog.text
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


async def test_database_errors_are_still_logged_with_traceback(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("ERROR"):
        await _raise_inside_session(OperationalError("SELECT 1", {}, Exception("disk I/O error")))
    records = [r for r in caplog.records if "Database session error" in r.getMessage()]
    assert records and records[0].levelname == "ERROR" and records[0].exc_info is not None


async def test_unexpected_errors_are_logged_with_traceback(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("ERROR"):
        await _raise_inside_session(RuntimeError("boom"))
    assert any(r.levelname == "ERROR" and r.exc_info for r in caplog.records)
