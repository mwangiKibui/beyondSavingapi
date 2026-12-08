import asyncio
import os
from datetime import datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app

NAIROBI = ZoneInfo("Africa/Nairobi")


@pytest.fixture
async def planner(monkeypatch):
    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated PostgreSQL database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=4) as pool:
        owner, other = uuid4(), uuid4()
        await pool.executemany("""
            INSERT INTO users(id,email,first_name,last_name,password_hash) VALUES ($1,$2,'Test','Planner','unused')
        """, [(owner, f"{owner}@example.com"), (other, f"{other}@example.com")])
        monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: pool)
        monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: owner)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                yield client, pool, owner, other
        finally:
            await pool.execute("""
                DELETE FROM allocations WHERE transaction_id IN (
                    SELECT t.id FROM transactions t JOIN accounts a ON a.id = t.account_id
                    WHERE a.user_id=ANY($1::uuid[])
                )
            """, [owner, other])
            await pool.execute("DELETE FROM users WHERE id=ANY($1::uuid[])", [owner, other])


def midnight(days: int) -> datetime:
    day = datetime.now(NAIROBI).date() + timedelta(days=days)
    return datetime.combine(day, time.min, NAIROBI)


async def create(client, start, end):
    response = await client.post("/money-plans", json={
        "period": "custom", "starts_at": start.isoformat(), "ends_at": end.isoformat(),
    })
    assert response.status_code == 201, response.text
    return response.json()


def plan_url(plan):
    return f"/money-plans/{plan['id']}"


async def test_nairobi_status_boundaries_and_list_filters(planner):
    client, pool, _, _ = planner
    future = await create(client, midnight(1), midnight(2))
    starts_today = await create(client, midnight(0), midnight(2))
    last_day_today = await create(client, midnight(-1), midnight(1))
    closed = await create(client, midnight(-1), midnight(0))
    legacy = await create(client, midnight(-2), midnight(0) + timedelta(hours=23))
    archived = await create(client, midnight(-3), midnight(1))
    await pool.execute("UPDATE money_plans SET status='archived' WHERE id=$1", archived["id"])

    expected = {
        "draft": [future],
        "active": [starts_today, last_day_today, legacy],
        "closed": [closed],
        "archived": [archived],
    }
    for status, plans in expected.items():
        response = await client.get("/money-plans", params={"status": status})
        assert response.status_code == 200, response.text
        assert {row["id"] for row in response.json()["items"]} == {plan["id"] for plan in plans}
        for plan in plans:
            detail = await client.get(plan_url(plan))
            assert detail.status_code == 200, detail.text
            assert detail.json()["status"] == status

    assert datetime.fromisoformat(starts_today["status_since"]) == midnight(0)
    assert datetime.fromisoformat(closed["status_since"]) == midnight(0)
    assert future["status_since"] == future["created_at"]


async def test_only_owned_draft_can_start_and_owned_plans_can_be_deleted(planner, monkeypatch):
    client, _, _, other = planner
    draft = await create(client, midnight(2), midnight(3))
    closed = await create(client, midnight(-2), midnight(0))
    disposable = await create(client, midnight(2), midnight(4))
    url = plan_url(draft)
    with monkeypatch.context() as viewer:
        viewer.setitem(app.dependency_overrides, get_current_user_id, lambda: other)
        assert (await client.post(f"{url}/start")).status_code == 404
        assert (await client.delete(url)).status_code == 404
    first, second = await asyncio.gather(*(client.post(f"{url}/start") for _ in range(2)))
    assert {first.status_code, second.status_code} == {200, 409}
    started = next(response.json() for response in (first, second) if response.status_code == 200)
    assert started["status"] == "active"
    assert started["started_at"] == started["status_since"]
    assert (await client.get(url)).json()["status"] == "active"
    assert (await client.delete(url)).status_code == 204
    assert (await client.post(f"{plan_url(closed)}/start")).status_code == 409
    assert (await client.delete(plan_url(closed))).status_code == 204
    assert (await client.delete(plan_url(disposable))).status_code == 204


async def test_closed_plan_actuals_and_unallocated_are_scoped_to_plan(planner):
    client, pool, owner, other = planner
    plan = await create(client, midnight(-5), midnight(0))
    url = plan_url(plan)
    category = await pool.fetchval("""
        INSERT INTO categories(user_id,type,name) VALUES ($1,'expense','Groceries') RETURNING id
    """, owner)
    account, foreign = [
        await pool.fetchval("""
            INSERT INTO accounts(user_id,account_type,nickname,account_number)
            VALUES ($1,'bank','Test',$2) RETURNING id
        """, user, str(uuid4())) for user in (owner, other)
    ]

    async def transaction(amount, *, account_id=account, day=-1, currency="KES", direction="out"):
        return await pool.fetchval("""
            INSERT INTO transactions(account_id,amount,direction,currency,txn_date)
            VALUES ($1,$2,$3,$4,$5) RETURNING id
        """, account_id, amount, direction, currency, midnight(day).date())

    entry = await client.post(f"{url}/entries", json={
        "kind": "expense", "label": "Groceries", "amount": "500", "category_id": str(category),
    })
    assert entry.status_code == 201, entry.text
    allocated = await transaction(350, day=-5)
    refund = await transaction(50, direction="in")
    no_allocation = await transaction(700)
    await pool.executemany("""
        INSERT INTO allocations(transaction_id,category_id,amount,currency,original_amount,original_currency)
        VALUES ($1,$2,$3,'KES',$3,'KES')
    """, [(allocated, category, 350), (refund, category, 50), (no_allocation, None, 700)])
    await transaction(45)
    await transaction(900, day=0)
    await transaction(200, currency="USD")
    await transaction(100, account_id=foreign)

    response = await client.get(url)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "closed"
    assert result["unallocated"] == {"count": 1, "amount": "45.00"}
    assert Decimal(result["actual"]["spending"]) == Decimal("1000.00")
    assert result["entry_actuals"] == {entry.json()["id"]: "300.00"}


async def test_nested_windows_are_allowed_but_identical_calendar_dates_conflict(planner):
    client, _, _, _ = planner
    start = midnight(1)
    await create(client, start, midnight(32))
    week = await create(client, start, midnight(8))
    await create(client, start, midnight(4))
    duplicate = await client.post("/money-plans", json={
        "name": "Different alias", "period": "weekly",
        "starts_at": (start + timedelta(hours=1)).isoformat(),
        "ends_at": (midnight(8) - timedelta(seconds=1)).isoformat(),
    })
    assert duplicate.status_code == 409
    changed = await client.patch(f"/money-plans/{week['id']}", json={"ends_at": midnight(4).isoformat()})
    assert changed.status_code == 409


async def test_batch_plan_entries_save_together_and_count_occurrences(planner):
    client, _, _, _ = planner
    plan = await create(client, midnight(1), midnight(32))
    url = plan_url(plan)
    rent = {"kind": "expense", "label": "Rent", "amount": "30000.00", "occurrences": 12}
    invalid = {"kind": "expense", "label": "Fuel", "amount": "1000.00", "category_id": str(uuid4())}
    rejected = await client.post(f"{url}/entries/batch", json=[rent, invalid])
    assert rejected.status_code == 422, rejected.text
    assert (await client.get(url)).json()["entries"] == []

    saved = await client.post(f"{url}/entries/batch", json=[rent, {"kind": "expense", "label": "Fuel", "amount": "1000.00"}])
    assert saved.status_code == 201, saved.text
    assert [entry["occurrences"] for entry in saved.json()] == [12, 1]
    detail = (await client.get(url)).json()
    assert detail["summary"]["spending"] == "361000.00"
    assert [entry["label"] for entry in detail["entries"]] == ["Rent", "Fuel"]
