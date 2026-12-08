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
from app.repositories import money_plans


PLAN, ENTRY = uuid4(), uuid4()
URL = f"/money-plans/{PLAN}/entries/{ENTRY}"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as http:
        yield http


@pytest.fixture
def user():
    owner = uuid4()
    app.dependency_overrides[get_current_user_id] = lambda: owner
    app.dependency_overrides[get_pool] = lambda: object()
    yield owner
    app.dependency_overrides.pop(get_pool)
    app.dependency_overrides.pop(get_current_user_id)


@pytest.mark.parametrize("method", ["patch", "delete"])
def test_edit_requires_auth(client, method):
    assert client.request(method, URL, json={"amount": "750"}).status_code == 401


@pytest.mark.parametrize("change", [
    {}, {"sort_order": 7}, {"label": None}, {"label": "   "}, {"kind": None},
    {"amount": None}, {"entry_type": None}, {"kind": "credit"}, {"amount": "-1"},
    {"amount": "5.333"}, {"amount": "10000000000000000"},
])
def test_invalid_patch(client, user, change):
    assert client.patch(URL, json=change).status_code == 422


def test_patch_preserves_omitted_fields_and_accepts_explicit_nulls(client, user, monkeypatch):
    stored = dict(id=ENTRY, plan_id=PLAN, kind="expense", entry_type="general", label="Bus",
                  amount=Decimal("750.05"), category_id=None, expected_date=date(2027, 1, 10),
                  note=None, sort_order=2, created_at="2026-12-04T08:00:00Z", updated_at="2026-12-04T08:30:00Z")
    patch = AsyncMock(return_value=stored)
    monkeypatch.setattr("app.api.money_plans.update_money_plan_entry", patch)
    response = client.patch(URL, json={"label": " Bus ", "amount": "750.05", "category_id": None, "note": None})
    assert response.status_code == 200
    assert response.json()["expected_date"] == "2027-01-10"
    assert patch.await_args.kwargs == dict(user_id=user, plan_id=PLAN, entry_id=ENTRY,
                                          changes=dict(label="Bus", amount=Decimal("750.05"), category_id=None, note=None))


@pytest.mark.parametrize("outcome", ["invalid_category", "invalid_entry_type"])
def test_patch_rejects_invalid_resulting_entry(client, user, monkeypatch, outcome):
    monkeypatch.setattr("app.api.money_plans.update_money_plan_entry", AsyncMock(return_value=outcome))
    assert client.patch(URL, json={"kind": "income"}).status_code == 422


def test_delete_returns_empty_204(client, user, monkeypatch):
    delete = AsyncMock(return_value="deleted")
    monkeypatch.setattr("app.api.money_plans.delete_money_plan_entry", delete)
    response = client.delete(URL)
    assert response.status_code == 204 and response.content == b""
    assert delete.await_args.kwargs == dict(user_id=user, plan_id=PLAN, entry_id=ENTRY)


@pytest.mark.parametrize(("method", "operation"), [("patch", "update"), ("delete", "delete")])
@pytest.mark.parametrize(("outcome", "code"), [("not_found", 404), ("not_draft", 409), (RuntimeError("private db info"), 500)])
def test_target_errors(client, user, monkeypatch, method, operation, outcome, code):
    action = AsyncMock(side_effect=outcome) if isinstance(outcome, Exception) else AsyncMock(return_value=outcome)
    monkeypatch.setattr(f"app.api.money_plans.{operation}_money_plan_entry", action)
    response = client.request(method, URL, json={"amount": 9})
    assert response.status_code == code
    assert "private db info" not in response.text


async def test_edits_are_scoped_atomic_and_recompute_totals():
    dsn = os.environ.get("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated test database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=4) as pool:
        owner, stranger = uuid4(), uuid4()
        try:
            await pool.executemany(
                "INSERT INTO users(id,email,first_name,last_name,password_hash) VALUES ($1,$2,'A','B','unused')",
                [(i, f"planner-{i}@example.com") for i in (owner, stranger)],
            )
            plans = await pool.fetch(
                """INSERT INTO money_plans(user_id,period,starts_at,ends_at)
                   SELECT $1,'custom',now(),now()+days*interval '1 day' FROM generate_series(5,6) AS days RETURNING id""", owner,
            )
            plan, other_plan = (row["id"] for row in plans)
            category = await pool.fetchval(
                "INSERT INTO categories(user_id,name,type) VALUES ($1,'Bus','expense') RETURNING id", owner,
            )
            income_cat = await pool.fetchval(
                "INSERT INTO categories(user_id,name,type) VALUES ($1,'Salary','income') RETURNING id", owner,
            )
            other_cat = await pool.fetchval(
                "INSERT INTO categories(user_id,name,type) VALUES ($1,'Food','expense') RETURNING id", stranger,
            )

            async def add(kind, amount, cat=None):
                return await money_plans.add_money_plan_entry(
                    pool, user_id=owner, plan_id=plan, kind=kind, entry_type="general", label="Line",
                    amount=Decimal(amount), category_id=cat, expected_date=date(2027, 1, 1), note="Note",
                )
            income = await add("income", "10000")
            entry = await add("expense", "500", category)
            target = dict(user_id=owner, plan_id=plan, entry_id=entry["id"])

            async def patch(**changes):
                return await money_plans.update_money_plan_entry(pool, changes=changes, **target)

            for wrong in [dict(user_id=stranger), dict(plan_id=other_plan), dict(entry_id=uuid4())]:
                ids = target | wrong
                assert await money_plans.update_money_plan_entry(pool, changes={"label": "X"}, **ids) == "not_found"
                assert await money_plans.delete_money_plan_entry(pool, **ids) == "not_found"

            assert await patch(category_id=other_cat) == "invalid_category"
            assert await patch(category_id=income_cat) == "invalid_category"
            assert await patch(kind="income") == "invalid_category"
            assert await patch(kind="income", entry_type="saving", category_id=None) == "invalid_entry_type"
            await asyncio.gather(patch(amount=Decimal("750.25")), patch(label="Transport"))
            changed = await patch(category_id=None, note=None, expected_date=None)
            assert changed["amount"] == Decimal("750.25") and changed["label"] == "Transport"
            assert changed["category_id"] is changed["note"] is changed["expected_date"] is None
            assert changed["sort_order"] == entry["sort_order"]
            detail = await money_plans.get_money_plan(pool, user_id=owner, plan_id=plan)
            assert detail["summary"]["left_over"] == Decimal("9249.75")
            changed = await patch(kind="income", category_id=income_cat)
            assert changed["kind"] == "income" and changed["category_id"] == income_cat
            assert await money_plans.delete_money_plan_entry(pool, **target) == "deleted"
            assert await money_plans.delete_money_plan_entry(pool, **target) == "not_found"
            detail = await money_plans.get_money_plan(pool, user_id=owner, plan_id=plan)
            assert detail["summary"]["left_over"] == Decimal("10000")
            assert [r["id"] for r in detail["entries"]] == [income["id"]]
            await pool.execute("UPDATE money_plans SET status='archived' WHERE id=$1", plan)
            target["entry_id"] = income["id"]
            assert await patch(amount=Decimal("8")) == "not_draft"
            assert await money_plans.delete_money_plan_entry(pool, **target) == "not_draft"
        finally:
            await pool.execute("DELETE FROM users WHERE id=ANY($1::uuid[])", [owner, stranger])
