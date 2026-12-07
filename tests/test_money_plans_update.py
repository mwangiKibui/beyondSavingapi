import asyncio
import os
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app
from app.repositories import money_plans


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as http:
        yield http


@pytest.fixture
def owner(monkeypatch):
    user = uuid4()
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: user)
    return user


URL = f"/money-plans/{uuid4()}"


def test_patch_requires_authentication(client):
    assert client.patch(URL, json={"name": "Salary"}).status_code == 401


@pytest.mark.parametrize("change", [
    {}, {"status": "draft"}, {"currency": None}, {"currency": "KE"},
    {"currency": "A1C"}, {"period": None}, {"period": "quarterly"},
    {"starts_at": None}, {"ends_at": None}, {"starts_at": "tomorrow"},
])
def test_patch_rejects_invalid_fields(client, owner, change):
    assert client.patch(URL, json=change).status_code == 422


def test_patch_returns_unavailable_when_pool_is_missing(client, owner, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: None)
    assert client.patch(URL, json={"name": "Rent"}).status_code == 503


def test_patch_hides_unexpected_errors(client, owner, monkeypatch, caplog):
    monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: object())
    monkeypatch.setattr("app.api.money_plans.update_money_plan", AsyncMock(side_effect=RuntimeError("private detail")))
    response = client.patch(URL, json={"name": "Rent"})
    assert response.status_code == 500
    assert "private detail" not in response.text
    assert "private detail" in caplog.text


@pytest.fixture
async def draft(owner, monkeypatch):
    dsn = os.environ.get("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated test database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=4) as pool:
        monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: pool)
        await pool.execute(
            "INSERT INTO users(id,email,first_name,last_name,password_hash) VALUES ($1,$2,'A','B','unused')",
            owner, f"planner-{owner}@example.com",
        )
        try:
            plan = await money_plans.create_money_plan(
                pool, user_id=owner, name="January", period="monthly",
                starts_at=datetime(2027, 1, 1, tzinfo=timezone.utc), ends_at=datetime(2027, 2, 1, tzinfo=timezone.utc),
            )
            await pool.execute(
                "INSERT INTO money_plan_entries(plan_id,kind,label,amount) VALUES ($1,'income','Salary',1234.56)",
                plan["id"],
            )
            url = f"/money-plans/{plan['id']}"
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
                yield http, pool, url, plan["id"]
        finally:
            await pool.execute("DELETE FROM users WHERE id=$1", owner)


async def test_rename_preserves_omitted_fields_and_accepts_explicit_null(draft):
    http, _, url, _ = draft
    original = (await http.get(url)).json()
    response = await http.patch(url, json={"name": "  New job  "})
    assert response.status_code == 200
    metadata = response.json()
    assert metadata["name"] == "New job"
    assert metadata["updated_at"] > original["updated_at"]
    assert metadata.keys() == original.keys() - {
        "entries", "summary", "entry_count", "alert_category_ids", "alert_level_templates",
    }
    for key in metadata.keys() - {"name", "updated_at"}:
        assert metadata[key] == original[key]
    assert (await http.patch(url, json={"name": None})).json()["name"] is None


async def test_invalid_resulting_window_preserves_entire_plan(draft):
    http, _, url, _ = draft
    original = (await http.get(url)).json()
    for changes in [{"ends_at": original["starts_at"]}, {"starts_at": "2027-03-01T00:00:00Z"}]:
        response = await http.patch(url, json={"name": "Should roll back", **changes})
        assert response.status_code == 422
        assert "ends_at" in response.json()["detail"]
        assert (await http.get(url)).json() == original


async def test_concurrent_metadata_changes_preserve_each_other_and_entries(draft):
    http, _, url, _ = draft
    original = (await http.get(url)).json()
    results = await asyncio.gather(
        http.patch(url, json={"currency": " usd ", "period": "custom"}),
        http.patch(url, json={"starts_at": "2026-12-31T00:00:00+03:00", "name": " "}),
    )
    assert [r.status_code for r in results] == [200, 200]
    changed = (await http.get(url)).json()
    assert changed["name"] is None and changed["currency"] == "USD" and changed["period"] == "custom"
    assert changed["starts_at"] == "2026-12-30T21:00:00Z" and changed["ends_at"] == original["ends_at"]
    assert changed["entries"] == original["entries"] and changed["summary"] == original["summary"]


async def test_patch_only_changes_owned_drafts(draft, monkeypatch):
    http, pool, url, plan_id = draft
    assert (await http.patch(f"/money-plans/{uuid4()}", json={"name": "Other"})).status_code == 404
    with monkeypatch.context() as other:
        other.setitem(app.dependency_overrides, get_current_user_id, lambda: uuid4())
        assert (await http.patch(url, json={"name": "Other"})).status_code == 404
    for status in ["converted", "archived"]:
        await pool.execute(
            """UPDATE money_plans SET status=$2,
               converted_at=CASE WHEN $2='converted' THEN now() END WHERE id=$1""", plan_id, status,
        )
        assert (await http.patch(url, json={"name": "Other"})).status_code == 409
    assert await pool.fetchval("SELECT name FROM money_plans WHERE id=$1", plan_id) == "January"
