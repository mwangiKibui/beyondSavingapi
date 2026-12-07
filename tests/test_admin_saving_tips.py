import os
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import get_current_user_id
from app.main import app

URL = "/admin/saving-tips"
TIP = {
    "title": "Save for a trip", "body": "Plan recurring contributions.", "theme": "Budgeting",
    "contributor": "Example author", "source_type": "article",
    "source_url": "https://example.org/guide", "reviewed_at": "2026-12-07",
}
ENDPOINTS = [
    ("GET", URL, None), ("POST", URL, TIP),
    ("PATCH", f"{URL}/{uuid4()}", {"title": "Updated"}),
    ("DELETE", f"{URL}/{uuid4()}", None),
]


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


@pytest.fixture
def logged_in(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, uuid4)
    monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: AsyncMock())


@pytest.fixture
def admin(logged_in, monkeypatch):
    monkeypatch.setattr("app.core.security.get_user_by_id", AsyncMock(return_value={"role": "admin"}))


@pytest.mark.parametrize("method,url,body", ENDPOINTS)
async def test_requires_admin(client, monkeypatch, method, url, body):
    assert (await client.request(method, url, json=body)).status_code == 401
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, uuid4)
    monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: object())
    monkeypatch.setattr("app.core.security.get_user_by_id", AsyncMock(return_value={"role": "user"}))
    assert (await client.request(method, url, json=body)).status_code == 403


@pytest.mark.parametrize("field,value", [
    ("title", "   "), ("body", "a\x00b"), ("contributor", None), ("theme", "\t"), ("source_type", "unknown"),
    ("source_url", "ftp://example.org"), ("source_url", "https:///missing-host"),
    ("source_url", "javascript:alert(1)"), ("source_url", "https://exam ple.org"),
    ("source_url", "https://user:secret@example.org/tip"), ("source_url", "https://example.org/\x01"),
    ("reviewed_at", "2026-02-30"), ("reviewed_at", 20261207),
])
async def test_invalid_content_rejected_on_create_and_update(client, admin, field, value):
    assert (await client.post(URL, json={**TIP, field: value})).status_code == 422
    assert (await client.patch(f"{URL}/{uuid4()}", json={field: value})).status_code == 422


@pytest.mark.parametrize("fields", [{}, {"id": str(uuid4())}, {"is_active": None}])
async def test_update_requires_known_non_null_fields(client, admin, fields):
    assert (await client.patch(f"{URL}/{uuid4()}", json=fields)).status_code == 422


@pytest.mark.parametrize("method,url,body", ENDPOINTS)
async def test_db_errors_are_generic(client, admin, monkeypatch, method, url, body):
    pool = AsyncMock()
    pool.fetch.side_effect = pool.fetchrow.side_effect = RuntimeError("internal storage details")
    monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: pool)
    response = await client.request(method, url, json=body)
    assert response.status_code == 500
    assert response.json() == {"detail": GENERIC_ERROR_MESSAGE}


async def test_lifecycle_updates_both_admin_and_public_catalogues(client, admin, monkeypatch):
    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated test database")
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("CREATE TEMP TABLE saving_tips (LIKE public.saving_tips INCLUDING ALL)")
        monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: conn)

        assert (await client.get(URL)).json() == {"items": []}
        created = await client.post(URL, json={**TIP, "title": "  Save for a trip  "})
        assert created.status_code == 201, created.text
        tip = created.json()
        assert tip == {**TIP, "id": tip["id"], "is_active": True}
        path = f"{URL}/{tip['id']}"
        edited = await client.patch(path, json={"title": "Holiday saving", "theme": "Travel"})
        assert edited.status_code == 200
        assert edited.json() == {**tip, "title": "Holiday saving", "theme": "Travel"}
        public = (await client.get("/saving-tips")).json()["themes"]
        assert public[0]["theme"] == "Travel" and public[0]["tips"][0]["title"] == "Holiday saving"

        for _ in range(2):
            assert (await client.delete(path)).status_code == 204
        assert (await client.get(URL)).json() == {"items": [{**edited.json(), "is_active": False}]}
        assert (await client.get("/saving-tips")).json() == {"themes": []}
        assert (await client.patch(path, json={"is_active": True})).json() == edited.json()
        assert (await client.get("/saving-tips")).json()["themes"] == public

        missing = f"{URL}/{uuid4()}"
        assert (await client.delete(missing)).status_code == 404
        assert (await client.patch(missing, json={"is_active": True})).status_code == 404
    finally:
        await conn.close()
