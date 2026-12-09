"""ab-309: admin list of plans with their limits, and editing one limit.
Repositories mocked; the SQL is checked in the live run."""

import os
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app

API = "app.api.admin_plans"
FREE_ID = uuid4()
FREE = {"id": FREE_ID, "key": "free", "name": "Free", "status": "published",
        "pricing_model": "subscription", "pricing_items": [],
        "monthly_price_minor": None, "yearly_price_minor": None, "monthly_sms": 0, "monthly_email": 0, "limits": [
    {"limit_key": "accounts_max", "value": None},
    {"limit_key": "ai_layout_proposals_per_day", "value": 5},
    {"limit_key": "statement_imports_per_day", "value": None},
]}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def pool():
    app.dependency_overrides[get_pool] = lambda: object()
    yield
    app.dependency_overrides.pop(get_pool, None)


def as_role(monkeypatch, role):
    user_id = uuid4()
    app.dependency_overrides[get_current_user_id] = lambda: user_id
    monkeypatch.setattr("app.core.security.get_user_by_id", AsyncMock(return_value={"id": user_id, "role": role}))
    return user_id


@pytest.fixture
def admin(monkeypatch, pool):
    yield as_role(monkeypatch, "super_admin")
    app.dependency_overrides.pop(get_current_user_id, None)


@pytest.fixture
def repo(monkeypatch):
    mocks = {
        "list_plans_with_limits": AsyncMock(return_value=[FREE]),
        "update_plan_limit": AsyncMock(side_effect=lambda conn, *, plan_id, limit_key, value: {
            "limit_key": limit_key, "value": value}),
        "plan_exists": AsyncMock(return_value=True),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(f"{API}.{name}", mock)
    return mocks


def url(plan_id=FREE_ID, key="statement_imports_per_day"):
    return f"/admin/plans/{plan_id}/limits/{key}"


# --- access -----------------------------------------------------------------


def test_requires_login(client, pool):
    assert client.get("/admin/plans").status_code == 401
    assert client.get("/admin/pricing-features").status_code == 401


def test_non_admin_is_forbidden(client, pool, monkeypatch, repo):
    as_role(monkeypatch, "user")
    try:
        assert client.get("/admin/plans").status_code == 403
        assert client.get("/admin/pricing-features").status_code == 403
        assert client.patch(url(), json={"value": 5}).status_code == 403
    finally:
        app.dependency_overrides.pop(get_current_user_id, None)
    repo["update_plan_limit"].assert_not_called()


# --- list -------------------------------------------------------------------


def test_lists_plans_with_limits(client, admin, repo):
    r = client.get("/admin/plans")
    assert r.status_code == 200
    assert r.json() == [{**FREE, "id": str(FREE_ID)}]


def test_lists_the_available_product_features(client, admin):
    response = client.get("/admin/pricing-features")
    assert response.status_code == 200
    assert {feature["key"] for feature in response.json()} == {
        "accounts", "transactions", "uploads", "planner", "loans", "reports", "notifications",
    }


def test_list_error_is_generic(client, admin, repo):
    repo["list_plans_with_limits"].side_effect = RuntimeError("secret detail")
    r = client.get("/admin/plans")
    assert r.status_code == 500 and "secret" not in r.text


# --- patch ------------------------------------------------------------------


@pytest.mark.parametrize("value", [5, 0, None])
def test_sets_a_value_or_unlimited(client, admin, repo, value):
    r = client.patch(url(), json={"value": value})

    assert r.status_code == 200
    assert r.json() == {"limit_key": "statement_imports_per_day", "value": value}
    kwargs = repo["update_plan_limit"].await_args.kwargs
    assert kwargs == {"plan_id": FREE_ID, "limit_key": "statement_imports_per_day", "value": value}


@pytest.mark.parametrize("payload", [{"value": -1}, {}, {"value": "5"}, {"value": 1.5}, {"value": True}])
def test_rejects_bad_values(client, admin, repo, payload):
    assert client.patch(url(), json=payload).status_code == 422
    repo["update_plan_limit"].assert_not_called()


def test_rejects_an_unknown_key(client, admin, repo):
    assert client.patch(url(key="exports_per_day"), json={"value": 1}).status_code == 422
    repo["update_plan_limit"].assert_not_called()


def test_unknown_plan_is_404(client, admin, repo):
    repo["update_plan_limit"].side_effect = None
    repo["update_plan_limit"].return_value = None
    repo["plan_exists"].return_value = False

    r = client.patch(url(plan_id=uuid4()), json={"value": 1})

    assert r.status_code == 404 and r.json()["detail"] == "Plan not found"


def test_plan_without_that_limit_row_is_404(client, admin, repo):
    repo["update_plan_limit"].side_effect = None
    repo["update_plan_limit"].return_value = None

    r = client.patch(url(), json={"value": 1})

    assert r.status_code == 404 and r.json()["detail"] == "This plan has no such limit"


async def test_pricing_plan_lifecycle_on_postgresql():
    dsn = os.environ.get("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated disposable database")
    conn = await asyncpg.connect(dsn)
    user_id = uuid4()
    previous = app.dependency_overrides.copy()

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn

        def __getattr__(self, name):
            return getattr(conn, name)

    transaction = conn.transaction()
    await transaction.start()
    try:
        await conn.execute(
            """INSERT INTO users (id,email,first_name,last_name,password_hash,role)
               VALUES ($1,$2,'Test','Admin','unused','admin')""",
            user_id, f"{user_id}@example.com",
        )
        app.dependency_overrides[get_pool] = Pool
        app.dependency_overrides[get_current_user_id] = lambda: user_id
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            payload = {"name": "Pro", "key": f"pro_{user_id.hex}", "status": "draft",
                       "pricing_model": "subscription", "pricing_items": [],
                       "monthly_price_minor": None, "yearly_price_minor": None, "monthly_sms": 20, "monthly_email": 100}
            created = await client.post("/admin/plans", json=payload)
            assert created.status_code == 201, created.text
            plan = created.json()
            assert plan["monthly_sms"] == 20 and len(plan["limits"]) == 3
            assert (await client.post("/admin/plans", json=payload)).status_code == 409
            plan_id = plan["id"]
            path = f"/admin/plans/{plan_id}"
            payload.pop("key")
            payload["status"] = "published"
            assert (await client.put(path, json=payload)).status_code == 422
            payload.update(monthly_price_minor=49_900, yearly_price_minor=499_000)
            published = await client.put(path, json=payload)
            assert published.status_code == 200, published.text
            assert published.json()["yearly_price_minor"] == 499_000
            await client.put(path, json=payload)
            payload.update(monthly_price_minor=59_900, yearly_price_minor=None)
            revised = await client.put(path, json=payload)
            assert revised.status_code == 200, revised.text
            assert revised.json()["monthly_email"] == 100
            assert revised.json()["yearly_price_minor"] is None
            prices = await conn.fetch(
                "SELECT amount_minor, retired_at FROM plan_prices WHERE plan_id = $1 ORDER BY amount_minor",
                plan_id,
            )
            assert [(p["amount_minor"], p["retired_at"] is None) for p in prices] == [
                (49_900, False), (59_900, True), (499_000, False),
            ]
            archived = await client.put(path, json={**payload, "status": "archived"})
            assert archived.json()["status"] == "archived"
            feature_payload = {
                "name": "Feature pack", "key": f"feature_{user_id.hex}", "status": "published",
                "pricing_model": "per_feature", "monthly_price_minor": None, "yearly_price_minor": None,
                "monthly_sms": 0, "monthly_email": 0,
                "pricing_items": [{"key": "planner", "name": "Untrusted name", "monthly_price_minor": 5000,
                    "yearly_price_minor": 50000, "unit_label": None, "unit_price_minor": None}],
            }
            feature = await client.post("/admin/plans", json=feature_payload)
            assert feature.status_code == 201, feature.text
            assert feature.json()["pricing_model"] == "per_feature"
            assert feature.json()["pricing_items"][0]["name"] == "Planner"
            assert feature.json()["pricing_items"][0]["monthly_price_minor"] == 5000
            feature_id = feature.json()["id"]
            feature_payload.pop("key")
            feature_payload["pricing_items"][0]["monthly_price_minor"] = 6000
            updated_feature = await client.put(f"/admin/plans/{feature_id}", json=feature_payload)
            assert updated_feature.status_code == 200, updated_feature.text
            assert updated_feature.json()["pricing_items"][0]["monthly_price_minor"] == 6000
            feature_prices = await conn.fetch(
                "SELECT billing_interval, amount_minor, retired_at FROM plan_prices WHERE plan_id = $1 AND item_key = 'planner' ORDER BY amount_minor",
                feature_id,
            )
            assert [(p["amount_minor"], p["retired_at"] is None) for p in feature_prices] == [
                (5000, False), (6000, True), (50000, True),
            ]
            usage_payload = {
                "name": "Metered", "key": f"metered_{user_id.hex}", "status": "published",
                "pricing_model": "usage_based", "monthly_price_minor": None, "yearly_price_minor": None,
                "monthly_sms": 0, "monthly_email": 0,
                "pricing_items": [{"key": "messages", "name": "Messages", "monthly_price_minor": None,
                    "yearly_price_minor": None, "unit_label": "message", "unit_price_minor": 250}],
            }
            usage = await client.post("/admin/plans", json=usage_payload)
            assert usage.status_code == 201, usage.text
            assert usage.json()["pricing_model"] == "usage_based"
            assert usage.json()["pricing_items"][0]["unit_price_minor"] == 250
            free_id = await conn.fetchval("SELECT id FROM plans WHERE key = 'free'")
            assert (await client.put(f"/admin/plans/{free_id}", json=payload)).status_code == 422
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        await transaction.rollback()
        await conn.close()


@pytest.mark.parametrize("pricing_model,items", [
    ("per_feature", [{"key": "planner", "name": "User supplied label", "monthly_price_minor": 500,
                       "yearly_price_minor": 5000, "unit_label": None, "unit_price_minor": None}]),
    ("usage_based", [{"key": "sms", "name": "SMS", "monthly_price_minor": None,
                      "yearly_price_minor": None, "unit_label": "message", "unit_price_minor": 2}]),
])
def test_published_non_subscription_plan_requires_pricing_items(client, admin, monkeypatch, pool, pricing_model, items):
    plan_id = uuid4()
    mock_create = AsyncMock(return_value=plan_id)
    mock_save = AsyncMock(return_value={**FREE, "id": plan_id, "key": "custom", "name": "Custom",
                                        "pricing_model": pricing_model, "pricing_items": items})
    monkeypatch.setattr(f"{API}.create_pricing_plan", mock_create)
    monkeypatch.setattr(f"{API}.save_pricing_plan", mock_save)
    class Transaction:
        async def __aenter__(self): return self
        async def __aexit__(self, *_): return False
    class Connection:
        def transaction(self): return Transaction()
    class TestPool:
        @asynccontextmanager
        async def acquire(self): yield Connection()
    app.dependency_overrides[get_pool] = TestPool
    payload = {"name": "Custom", "key": f"custom_{uuid4().hex}", "status": "published",
               "pricing_model": pricing_model, "pricing_items": items,
               "monthly_price_minor": None, "yearly_price_minor": None, "monthly_sms": 0,
               "monthly_email": 0}
    response = client.post("/admin/plans", json=payload)
    assert response.status_code == 201, response.text
    assert response.json()["pricing_model"] == pricing_model
    assert mock_save.await_args.kwargs["pricing_items"][0]["key"] == items[0]["key"]
    if pricing_model == "per_feature":
        assert mock_save.await_args.kwargs["pricing_items"][0]["name"] == "Planner"


@pytest.mark.parametrize("pricing_model,items", [
    ("per_feature", [{"key": "planner", "name": "Planner", "monthly_price_minor": None,
                       "yearly_price_minor": None, "unit_label": None, "unit_price_minor": None}]),
    ("usage_based", [{"key": "sms", "name": "SMS", "monthly_price_minor": None,
                      "yearly_price_minor": None, "unit_label": "message", "unit_price_minor": None}]),
])
def test_published_non_subscription_plan_requires_complete_item_prices(client, admin, monkeypatch, pool, pricing_model, items):
    mock_create = AsyncMock()
    monkeypatch.setattr(f"{API}.create_pricing_plan", mock_create)
    class Transaction:
        async def __aenter__(self): return self
        async def __aexit__(self, *_): return False
    class Connection:
        def transaction(self): return Transaction()
    class TestPool:
        @asynccontextmanager
        async def acquire(self): yield Connection()
    app.dependency_overrides[get_pool] = TestPool
    payload = {"name": "Custom", "key": f"custom_{uuid4().hex}", "status": "published",
               "pricing_model": pricing_model, "pricing_items": items,
               "monthly_price_minor": None, "yearly_price_minor": None, "monthly_sms": 0,
               "monthly_email": 0}
    response = client.post("/admin/plans", json=payload)
    assert response.status_code == 422
    mock_create.assert_not_called()


def test_per_feature_pricing_rejects_a_feature_outside_the_catalog(client, admin, monkeypatch, pool):
    mock_create = AsyncMock()
    monkeypatch.setattr(f"{API}.create_pricing_plan", mock_create)
    response = client.post("/admin/plans", json={
        "name": "Custom", "key": f"custom_{uuid4().hex}", "status": "published",
        "pricing_model": "per_feature", "monthly_price_minor": None, "yearly_price_minor": None,
        "monthly_sms": 0, "monthly_email": 0,
        "pricing_items": [{"key": "made_up", "name": "Made up", "monthly_price_minor": 100,
            "yearly_price_minor": None, "unit_label": None, "unit_price_minor": None}],
    })
    assert response.status_code == 422
    assert "available feature list" in response.json()["detail"]
    mock_create.assert_not_called()
