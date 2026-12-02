"""Public-demo guardrails (DEMO_MODE): daily caps, upload cap, retention, client config.

Every test also checks, or is paired with one that checks, that nothing changes when DEMO_MODE
is off (the default).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.jobs import get_job_enqueuer
from app.core.config import settings
from app.dependencies.storage import get_storage_provider
from app.jobs import tasks
from app.main import app
from app.models.ai_extraction import AIExtraction
from app.models.document import Document
from app.models.review_event import ReviewEvent
from app.models.user import User
from app.services.retention import purge_expired_documents
from app.storage.local import LocalStorageProvider
from tests.fakes.data import png_bytes
from tests.test_reviews import HALLUCINATED, _extract, _user

API = settings.API_V1_STR


@pytest.fixture
def demo(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    return monkeypatch


@pytest.fixture
def no_queue() -> None:
    app.dependency_overrides[get_job_enqueuer] = lambda: lambda job_id: None


async def _upload(client: AsyncClient, headers: dict[str, str], name: str = "inv.png", extra: bytes = b"") -> str:
    """Upload a PNG; ``extra`` makes the bytes distinct (identical uploads are de-duplicated)."""
    content = png_bytes() + extra
    res = await client.post(f"{API}/documents/upload", files={"file": (name, content, "image/png")}, headers=headers)
    assert res.status_code == 201, res.text
    return str(res.json()["data"]["document"]["id"])


async def _job(client: AsyncClient, headers: dict[str, str], doc_id: str, doc_type: str = "invoice") -> int:
    res = await client.post(f"{API}/jobs", json={"document_id": doc_id, "document_type": doc_type}, headers=headers)
    return res.status_code


# --------------------------------------------------------------------------- caps


async def test_per_user_daily_cap(
    client: AsyncClient, db_session: AsyncSession, demo: pytest.MonkeyPatch, no_queue: None
) -> None:
    demo.setattr(settings, "DEMO_DAILY_EXTRACTIONS_PER_USER", 2)
    user = await _user(client, db_session, "demo-user")
    doc = await _upload(client, user)
    assert [await _job(client, user, doc, t) for t in ("invoice", "receipt")] == [202, 202]
    assert await _job(client, user, doc, "invoice") == 200  # resubmission returns the existing job: not charged
    res = await client.post(f"{API}/jobs", json={"document_id": doc, "document_type": "utility_bill"}, headers=user)
    assert res.status_code == 429
    assert res.json()["errors"]["error_code"] == "DEMO_LIMIT_REACHED"
    assert 0 < int(res.headers["Retry-After"]) <= 86_400

    other = await _user(client, db_session, "demo-other")
    assert await _job(client, other, await _upload(client, other), "invoice") == 202  # per user, not global


async def test_global_daily_cap(
    client: AsyncClient, db_session: AsyncSession, demo: pytest.MonkeyPatch, no_queue: None
) -> None:
    demo.setattr(settings, "DEMO_DAILY_EXTRACTIONS_TOTAL", 2)
    a = await _user(client, db_session, "demo-a")
    b = await _user(client, db_session, "demo-b")
    doc_a, doc_b = await _upload(client, a), await _upload(client, b)
    assert await _job(client, a, doc_a) == 202
    assert await _job(client, b, doc_b) == 202
    assert await _job(client, b, doc_b, "receipt") == 429


async def test_sync_extract_is_charged_but_cached_results_are_free(
    client: AsyncClient, db_session: AsyncSession, demo: pytest.MonkeyPatch
) -> None:
    demo.setattr(settings, "DEMO_DAILY_EXTRACTIONS_PER_USER", 1)
    owner = await _user(client, db_session, "demo-sync")
    doc_id, _ = await _extract(client, owner, HALLUCINATED)  # charged (1/1)
    cached = await client.post(f"{API}/ai/extract/{doc_id}", json={"document_type": "invoice"}, headers=owner)
    assert cached.status_code == 200  # served from cache, no model call
    forced = await client.post(
        f"{API}/ai/extract/{doc_id}", json={"document_type": "invoice", "force_reextract": True}, headers=owner
    )
    assert forced.status_code == 429 and forced.json()["errors"]["error_code"] == "DEMO_LIMIT_REACHED"


async def test_caps_do_not_apply_when_demo_mode_is_off(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, no_queue: None
) -> None:
    assert settings.DEMO_MODE is False
    monkeypatch.setattr(settings, "DEMO_DAILY_EXTRACTIONS_PER_USER", 1)
    monkeypatch.setattr(settings, "DEMO_DAILY_EXTRACTIONS_TOTAL", 1)
    user = await _user(client, db_session, "nodemo")
    doc = await _upload(client, user)
    assert [await _job(client, user, doc, t) for t in ("invoice", "receipt", "utility_bill")] == [202, 202, 202]


# --------------------------------------------------------------------------- uploads


async def test_demo_upload_cap_is_5_mb(client: AsyncClient, db_session: AsyncSession, demo: pytest.MonkeyPatch) -> None:
    assert settings.max_upload_mb == 5
    user = await _user(client, db_session, "demo-big")
    big = png_bytes() + b"\0" * (6 * 1024 * 1024)
    res = await client.post(f"{API}/documents/upload", files={"file": ("big.png", big, "image/png")}, headers=user)
    assert res.status_code == 413


def test_upload_cap_unchanged_outside_demo_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    assert settings.max_upload_mb == settings.MAX_UPLOAD_SIZE_MB
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 2)
    assert settings.max_upload_mb == 2  # demo mode only ever lowers the cap


# --------------------------------------------------------------------------- client config


async def test_client_config_is_public_and_reports_demo_limits(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    off = (await client.get(f"{API}/config")).json()
    assert off == {
        "demo_mode": False,
        "max_upload_mb": settings.MAX_UPLOAD_SIZE_MB,
        "demo_daily_extractions_per_user": None,
        "demo_daily_extractions_total": None,
        "demo_retention_hours": None,
    }
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    on = (await client.get(f"{API}/config")).json()
    assert on == {
        "demo_mode": True,
        "max_upload_mb": 5,
        "demo_daily_extractions_per_user": 10,
        "demo_daily_extractions_total": 200,
        "demo_retention_hours": 24,
    }


# --------------------------------------------------------------------------- retention


async def test_retention_deletes_old_documents_and_everything_derived(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    storage = LocalStorageProvider(base_directory=str(tmp_path))
    app.dependency_overrides[get_storage_provider] = lambda: storage
    owner = await _user(client, db_session, "retained")
    reviewer = await _user(client, db_session, "retention-rev", role="reviewer")
    old_doc, data = await _extract(client, owner, HALLUCINATED)
    assert (
        await client.post(f"{API}/reviews/{data['id']}/reject", json={"reason": "wrong"}, headers=reviewer)
    ).status_code == 200
    new_doc = await _upload(client, owner, "new.png", extra=b"-new")

    old = await db_session.get(Document, uuid.UUID(old_doc))
    assert old is not None
    old_path = old.relative_path
    await db_session.execute(
        update(Document).where(Document.id == old.id).values(created_at=datetime.now(UTC) - timedelta(hours=25))
    )
    await db_session.commit()

    deleted = await purge_expired_documents(db_session, storage, retention_hours=24)

    assert deleted == 1
    assert await db_session.get(Document, uuid.UUID(new_doc)) is not None
    remaining = {
        model.__name__: await db_session.scalar(select(func.count()).select_from(model))
        for model in (Document, AIExtraction, ReviewEvent)
    }
    assert remaining == {"Document": 1, "AIExtraction": 0, "ReviewEvent": 0}
    assert await storage.exists(old_path) is False
    assert await db_session.scalar(select(func.count()).select_from(User)) == 2  # accounts are kept


async def test_retention_keeps_recent_documents(client: AsyncClient, db_session: AsyncSession, tmp_path: Path) -> None:
    storage = LocalStorageProvider(base_directory=str(tmp_path))
    app.dependency_overrides[get_storage_provider] = lambda: storage
    owner = await _user(client, db_session, "recent")
    await _upload(client, owner)
    assert await purge_expired_documents(db_session, storage, retention_hours=24) == 0


def test_purge_task_is_a_no_op_outside_demo_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    async def fake_purge() -> int:
        nonlocal called
        called = True
        return 0

    monkeypatch.setattr(tasks, "_purge", fake_purge)
    assert tasks.purge_demo_data() == 0 and called is False
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    tasks.purge_demo_data()
    assert called is True
