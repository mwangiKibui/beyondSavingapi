import asyncio
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import AuthContext, get_auth_context
from app.main import app
from app.repositories.legal import LegalDocumentsChanged, current_documents, record_consent
from app.repositories.users import create_user, get_user_by_id


def _document(kind: str) -> dict:
    return {"id": uuid4(), "kind": kind, "version": "1.0", "url": f"https://www.centrail.online/{kind}"}


@pytest.fixture
def client():
    pool = AsyncMock()
    user_id = uuid4()
    app.dependency_overrides[get_pool] = lambda: pool
    app.dependency_overrides[get_auth_context] = lambda: AuthContext(user_id, None, None, False)
    try:
        yield TestClient(app), pool
    finally:
        app.dependency_overrides.pop(get_pool)
        app.dependency_overrides.pop(get_auth_context)


def test_current_documents_returns_versions_and_disables_caching(client):
    http, pool = client
    terms, privacy = _document("terms"), _document("privacy")
    pool.fetch.return_value = [terms, privacy]

    response = http.get("/legal/current")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert [document["kind"] for document in response.json()] == ["terms", "privacy"]
    assert all(document["version"] == "1.0" for document in response.json())


def test_current_documents_requires_both_document_kinds(client):
    http, pool = client
    pool.fetch.return_value = [_document("terms")]
    assert http.get("/legal/current").status_code == 503


def test_impersonation_cannot_accept_for_another_user(client):
    http, _ = client
    app.dependency_overrides[get_auth_context] = lambda: AuthContext(uuid4(), uuid4(), uuid4(), False)
    assert http.post("/me/consents", json={"document_ids": [str(uuid4()), str(uuid4())]}).status_code == 403


def test_signup_rejects_stale_document_versions(client, monkeypatch):
    http, _ = client
    monkeypatch.setattr("app.api.auth.create_user", AsyncMock(side_effect=LegalDocumentsChanged))
    response = http.post("/auth/signup", json={
        "email": "demo@example.com", "first_name": "Demo", "last_name": "User",
        "password": "Testword1", "accept_terms": True, "document_ids": [str(uuid4()), str(uuid4())],
    })
    assert response.status_code == 409
    assert response.json()["code"] == "legal_documents_changed"
    assert "bs_session" not in response.cookies


@pytest.mark.asyncio
async def test_versions_are_atomic_idempotent_and_new_versions_require_consent():
    dsn = os.environ.get("LEGAL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LEGAL_TEST_DATABASE_URL to a disposable migrated PostgreSQL database")

    async with asyncpg.create_pool(dsn, min_size=1, max_size=3) as pool:
        documents = await current_documents(pool)
        original_ids = [document["id"] for document in documents]
        signup = {
            "email": f"{uuid4()}@example.com", "first_name": "Demo", "last_name": "User", "password_hash": "test",
            "ip": "127.0.0.1", "user_agent": "Consent test",
        }

        with pytest.raises(LegalDocumentsChanged):
            await create_user(pool, **signup, consent_document_ids=[uuid4(), uuid4()])
        assert not await pool.fetchval("SELECT EXISTS(SELECT 1 FROM users WHERE email = $1)", signup["email"])

        user = await create_user(pool, **signup, consent_document_ids=original_ids)
        user_id = user["id"]
        new_id = uuid4()

        async def accept(document_ids):
            async with pool.acquire() as conn, conn.transaction():
                await record_consent(
                    conn, user_id=user_id, method="prompt", document_ids=document_ids,
                    ip=signup["ip"], user_agent=signup["user_agent"],
                )

        try:
            recorded = await pool.fetch(
                "SELECT document_id, method, host(ip) AS ip, user_agent FROM user_consents WHERE user_id = $1", user_id,
            )
            assert {row["document_id"] for row in recorded} == set(original_ids)
            assert all(
                row["method"] == "signup_email" and row["ip"] == signup["ip"]
                and row["user_agent"] == signup["user_agent"]
                for row in recorded
            )
            assert not (await get_user_by_id(pool, user_id))["needs_consent"]

            async with pool.acquire() as conn, conn.transaction():
                await conn.execute("UPDATE legal_documents SET is_current = false WHERE kind = 'terms'")
                await conn.execute(
                    """
                    INSERT INTO legal_documents (id, kind, version, url, published_at, is_current)
                    VALUES ($1, 'terms', $2, 'https://www.centrail.online/terms', now(), true)
                    """,
                    new_id, f"test-{new_id}",
                )
            assert (await get_user_by_id(pool, user_id))["needs_consent"]
            with pytest.raises(LegalDocumentsChanged):
                await accept(original_ids)

            new_ids = [document["id"] for document in await current_documents(pool)]
            await asyncio.gather(accept(new_ids), accept(new_ids))
            assert not (await get_user_by_id(pool, user_id))["needs_consent"]
            history = await pool.fetch(
                "SELECT document_id, method FROM user_consents WHERE user_id = $1", user_id,
            )
            assert len(history) == 3
            assert {row["document_id"] for row in history if row["method"] == "prompt"} == {new_id}
        finally:
            async with pool.acquire() as conn, conn.transaction():
                await conn.execute("DELETE FROM users WHERE id = $1", user_id)
                await conn.execute("DELETE FROM legal_documents WHERE id = $1", new_id)
                await conn.execute("UPDATE legal_documents SET is_current = true WHERE id = ANY($1::uuid[])", original_ids)
