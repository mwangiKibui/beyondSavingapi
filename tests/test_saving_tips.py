import os
from datetime import date
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import get_current_user_id
from app.main import app


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


@pytest.fixture
def user(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, uuid4)


async def test_requires_login(client):
    assert (await client.get("/saving-tips")).status_code == 401


async def test_empty_catalogue(client, user, monkeypatch):
    pool = AsyncMock()
    pool.fetch.return_value = []
    monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: pool)
    response = await client.get("/saving-tips")
    assert response.status_code == 200
    assert response.json() == {"themes": []}


@pytest.mark.parametrize("unavailable,expected_status", [(True, 503), (False, 500)])
async def test_database_errors_are_generic(client, user, monkeypatch, unavailable, expected_status):
    pool = AsyncMock()
    pool.fetch.side_effect = RuntimeError("internal database details")
    monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: None if unavailable else pool)
    response = await client.get("/saving-tips")
    assert response.status_code == expected_status
    assert response.json() == {"detail": GENERIC_ERROR_MESSAGE}


async def test_groups_only_active_tips_with_credits_in_stable_order(client, user, monkeypatch):
    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated test database")
    conn = await asyncpg.connect(dsn)
    try:
        # Shadow the real catalogue on this connection so the endpoint reads
        # only our fixtures while still checking the migrated column definitions.
        await conn.execute("CREATE TEMP TABLE saving_tips (LIKE public.saving_tips INCLUDING DEFAULTS)")
        rows = [
            (UUID(int=4), "Planning", "Set a goal", True),
            (UUID(int=2), "Basics", "Start small", True),
            (UUID(int=1), "Basics", "Compare costs", True),
            (UUID(int=3), "Basics", "Past tip", False),
            (UUID(int=5), "Hidden theme", "Past tip", False),
        ]
        await conn.executemany("""
            INSERT INTO saving_tips
                (id, theme, title, body, contributor, source_type, source_url, reviewed_at, is_active)
            VALUES ($1, $2, $3, 'Guidance', 'Example contributor', 'article',
                    'https://example.org/guide', $5, $4)""",
            [(*row, date(2026, 12, 7)) for row in rows],
        )
        monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: conn)
        response = await client.get("/saving-tips")
        assert response.status_code == 200, response.text
        themes = response.json()["themes"]
        assert [(group["theme"], [tip["title"] for tip in group["tips"]]) for group in themes] == [
            ("Basics", ["Compare costs", "Start small"]), ("Planning", ["Set a goal"]),
        ]
        assert themes[0]["tips"][0] == {
            "id": str(UUID(int=1)), "title": "Compare costs", "body": "Guidance",
            "contributor": "Example contributor", "source_type": "article",
            "source_url": "https://example.org/guide", "reviewed_at": "2026-12-07",
        }
    finally:
        await conn.close()
