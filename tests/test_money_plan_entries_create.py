import asyncio
import os
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app

PLAN = uuid4()
URL = f"/money-plans/{PLAN}/entries"
PAYLOAD = {"kind": "income", "amount": "10000.25", "label": " Salary "}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def user():
    owner = uuid4()
    app.dependency_overrides[get_current_user_id] = lambda: owner
    app.dependency_overrides[get_pool] = lambda: object()
    yield owner
    app.dependency_overrides.pop(get_pool)
    app.dependency_overrides.pop(get_current_user_id)


def test_entry_requires_auth(client):
    assert client.post(URL, json=PAYLOAD).status_code == 401


def test_create_entry_preserves_cents_and_optional_details(client, user, monkeypatch):
    category_id = uuid4()
    stored = dict(id=uuid4(), plan_id=PLAN, kind="income", label="Salary", amount=Decimal("10000.25"),
                  entry_type="general", sort_order=0, category_id=category_id, note="First payday",
                  expected_date=date(2026, 12, 10), created_at="2026-12-01T00:00:00Z", updated_at="2026-12-01T00:00:00Z")
    create = AsyncMock(return_value=stored)
    monkeypatch.setattr("app.api.money_plans.add_money_plan_entry", create)
    response = client.post(URL, json={**PAYLOAD, "category_id": str(category_id), "note": "First payday",
                                     "expected_date": "2026-12-10"})
    assert response.status_code == 201
    assert response.json()["id"] == str(stored["id"])
    assert response.json()["amount"] == "10000.25"
    assert create.await_args.kwargs == dict(
        user_id=user, plan_id=PLAN, kind="income", entry_type="general", label="Salary", amount=Decimal("10000.25"),
        category_id=category_id, expected_date=date(2026, 12, 10), note="First payday",
        institution_id=None, institution_other=None, product_name=None, account_id=None,
        loan_outstanding=None, loan_end_date=None,
    )


@pytest.mark.parametrize("bad", [
    {"label": "   "}, {"entry_type": "loan_repayment"}, {"entry_type": "saving"}, {"entry_type": "fee"},
    {"amount": "-0.01"}, {"amount": "3.141"}, {"amount": "10000000000000000"}, {"kind": "credit"},
])
def test_invalid_entry(client, user, bad):
    assert client.post(URL, json={**PAYLOAD, **bad}).status_code == 422


@pytest.mark.parametrize(("outcome", "status"), [("not_found", 404), ("not_draft", 409), ("invalid_category", 422)])
def test_invalid_target(client, user, monkeypatch, outcome, status):
    monkeypatch.setattr("app.api.money_plans.add_money_plan_entry", AsyncMock(return_value=outcome))
    assert client.post(URL, json=PAYLOAD).status_code == status


async def test_concurrent_appends_and_owned_categories():
    from app.repositories.money_plans import add_money_plan_entry

    dsn = os.environ.get("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated test database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=4) as pool:
        owner, other = uuid4(), uuid4()
        try:
            await pool.executemany(
                "INSERT INTO users(id,email,first_name,last_name,password_hash) VALUES ($1,$2,'A','B','x')",
                [(i, f"planner-{i}@example.com") for i in (owner, other)],
            )
            plan = await pool.fetchval(
                """INSERT INTO money_plans(user_id, period, starts_at, ends_at)
                   VALUES ($1, 'custom', now(), now()+interval '2 days') RETURNING id""", owner,
            )
            cat = await pool.fetchval(
                "INSERT INTO categories(user_id, type, name) VALUES ($1, 'expense', 'Test') RETURNING id", owner,
            )
            foreign_cat = await pool.fetchval(
                "INSERT INTO categories(user_id, type, name) VALUES ($1, 'income', 'Test') RETURNING id", other,
            )
            async def add(**changes):
                fields = dict(plan_id=plan, user_id=owner, kind="income", entry_type="general", label="Salary",
                              amount=Decimal("0"), category_id=None, expected_date=None, note=None)
                return await add_money_plan_entry(pool, **(fields | changes))

            assert await add(user_id=other) == "not_found"
            assert await add(category_id=cat) == "invalid_category"
            assert await add(category_id=foreign_cat) == "invalid_category"
            rows = await asyncio.gather(add(), add(kind="expense", category_id=cat), add(kind="expense", entry_type="saving"))
            assert sorted(r["sort_order"] for r in rows) == [0, 1, 2]
            await pool.execute("UPDATE money_plans SET status='archived' WHERE id=$1", plan)
            assert await add() == "not_draft"
            assert await pool.fetchval("SELECT COUNT(*) FROM money_plan_entries WHERE plan_id=$1", plan) == 3
        finally:
            await pool.execute("DELETE FROM users WHERE id=ANY($1::uuid[])", [owner, other])
