import os
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app
from app.repositories.money_plans import get_money_plan, list_money_plans


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as session:
        yield session


@pytest.fixture
def detail_client(client):
    user_id, plan_id = uuid4(), uuid4()
    pool = MagicMock()
    conn = MagicMock(fetchrow=AsyncMock(), fetch=AsyncMock())
    pool.acquire.return_value.__aenter__.return_value = conn
    now = datetime.now(timezone.utc)
    conn.fetchrow.return_value = dict(
        id=plan_id, name="Test", period="monthly", starts_at=now, ends_at=now,
        currency="KES", status="draft", started_at=None, status_since=now, created_at=now, updated_at=now,
        alert_category_ids=[], alert_templates="{}", alert_level_templates="{}", alert_threshold=80,
    )
    app.dependency_overrides[get_current_user_id] = lambda: user_id
    app.dependency_overrides[get_pool] = lambda: pool
    try:
        yield client, conn, user_id, plan_id
    finally:
        app.dependency_overrides.pop(get_pool, None)
        app.dependency_overrides.pop(get_current_user_id, None)


def test_detail_requires_authentication(client):
    assert client.get(f"/money-plans/{uuid4()}").status_code == 401


def test_detail_hides_missing_or_foreign_plan(detail_client):
    client, conn, user_id, plan_id = detail_client
    conn.fetchrow.return_value = None
    response = client.get(f"/money-plans/{plan_id}")
    assert response.status_code == 404
    assert response.json()["detail"] == "Money plan not found"
    assert conn.fetchrow.await_args.args[1:] == (plan_id, user_id)
    conn.fetch.assert_not_awaited()


def test_empty_detail_returns_empty_entries_and_zero_summary(detail_client):
    client, conn, _, plan_id = detail_client
    conn.fetch.return_value = []
    response = client.get(f"/money-plans/{plan_id}")
    assert response.status_code == 200
    data = response.json()
    assert data["entries"] == [] and data["entry_count"] == 0
    assert data["summary"]["left_over"] == "0.00"
    assert data["summary"]["save_rate"] is None


def test_detail_preserves_line_fields_and_computes_totals(detail_client):
    client, conn, _, plan_id = detail_client
    now = datetime.now(timezone.utc)
    rows = [
        dict(id=uuid4(), plan_id=plan_id, kind=kind, entry_type=subtype, label=label,
             category_id=None, amount=Decimal(amount), occurrences=2 if label == "Rent" else 1, expected_date=now.date(), note="Monthly",
             sort_order=idx, created_at=now, updated_at=now)
        for idx, (kind, subtype, label, amount) in enumerate([
            ("income", "general", "Salary", "10000.00"),
            ("expense", "general", "Rent", "3000.00"),
            ("expense", "saving", "Emergency fund", "500.09"),
            ("expense", "loan_repayment", "Instalment", "1000.00"),
        ])
    ]
    conn.fetch.return_value = rows
    response = client.get(f"/money-plans/{plan_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["entry_count"] == len(rows)
    assert [r["id"] for r in body["entries"]] == [str(row["id"]) for row in rows]
    assert body["entries"][2]["expected_date"] == now.date().isoformat()
    assert body["entries"][2]["note"] == "Monthly"
    assert body["summary"] == {
        "income": "10000.00", "spending": "6000.00", "loan_repayments": "1000.00", "savings": "500.09",
        "left_over": "2499.91", "will_save": "3000.00", "save_rate": "30.00",
    }


def test_detail_db_failure_returns_generic_error(detail_client):
    client, conn, _, plan_id = detail_client
    conn.fetch.side_effect = RuntimeError("private query details")
    response = client.get(f"/money-plans/{plan_id}")
    assert response.status_code == 500
    assert response.json()["detail"] == "Something went wrong. Please try again."


async def test_detail_postgres_orders_entries_and_matches_list_summary():
    dsn = os.environ.get("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated test database")
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=1)
    owner = uuid4()
    try:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(
                """INSERT INTO users (id, email, first_name, last_name, password_hash)
                   VALUES ($1, $2, 'Test', 'Planner', 'unused')""", owner, f"{owner}@example.com",
            )
            plan_id = await conn.fetchval(
                """INSERT INTO money_plans (user_id, period, starts_at, ends_at)
                   VALUES ($1, 'monthly', '2026-12-01', '2027-01-01') RETURNING id""", owner,
            )
            await conn.executemany(
                """INSERT INTO money_plan_entries (plan_id, kind, entry_type, label, amount, sort_order)
                   VALUES ($1, $2, $3, $4, $5, $6)""",
                [(plan_id, "expense", "saving", "Emergency fund", Decimal("11.11"), 30),
                 (plan_id, "income", "general", "Salary", Decimal("10000.00"), 10),
                 (plan_id, "expense", "general", "Rent", Decimal("6000.00"), 20),
                 (plan_id, "expense", "loan_repayment", "Repayment", Decimal("127.43"), 40)],
            )
        detail = await get_money_plan(pool, user_id=owner, plan_id=plan_id)
        assert [row["label"] for row in detail["entries"]] == ["Salary", "Rent", "Emergency fund", "Repayment"]
        assert detail["entry_count"] == 4
        listed = await list_money_plans(pool, user_id=owner, status=None)
        assert detail["summary"] == listed[0]["summary"]
        assert await get_money_plan(pool, user_id=uuid4(), plan_id=plan_id) is None
    finally:
        await pool.execute("DELETE FROM users WHERE id = $1", owner)
        await pool.close()
