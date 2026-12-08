import csv
import io
import os
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app


@pytest.fixture
async def reporter(monkeypatch):
    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated PostgreSQL database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=4) as pool:
        owner, other = uuid4(), uuid4()
        await pool.executemany("""
            INSERT INTO users(id,email,first_name,last_name,password_hash)
            VALUES ($1,$2,'Test','Planner','unused')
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


async def test_report_reuses_actuals_for_explicit_and_fallback_matches(reporter, monkeypatch):
    client, pool, owner, other = reporter
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=7)
    plan, overlapping = [
        await pool.fetchval("""
            INSERT INTO money_plans (user_id, name, period, starts_at, ends_at)
            VALUES ($1, $2, 'custom', $3::date::timestamp AT TIME ZONE 'Africa/Nairobi',
                    $4::date::timestamp AT TIME ZONE 'Africa/Nairobi')
            RETURNING id
        """, owner, name, starts_at, end)
        for name, starts_at in (("Alpha & Beta", start), ("Overlapping plan", start - timedelta(days=1)))
    ]
    account = await pool.fetchval("""
        INSERT INTO accounts(user_id,account_type,nickname,account_number)
        VALUES ($1,'bank','Test',$2) RETURNING id
    """, owner, str(uuid4()))
    category, saving = [
        await pool.fetchval("""
            INSERT INTO categories(user_id,type,name,entry_type) VALUES ($1,'expense',$2,$3) RETURNING id
        """, owner, name, entry_type)
        for name, entry_type in (("Groceries", "general"), ("Savings", "saving"))
    ]
    loan = await pool.fetchval("""
        INSERT INTO loans_all(user_id,linked_account_id,kind,lender_other,currency,amount,instalment,
                              tracking_mode,opening_balance,opening_balance_date)
        VALUES ($1,$2,'overdraft','Testing lender','KES',1000,40,'existing',200,$3) RETURNING id
    """, owner, account, start - timedelta(days=1))

    async def entry(plan_id, label, category_id, entry_type, *, institution=None, loan_id=None):
        return await pool.fetchval("""
            INSERT INTO money_plan_entries(plan_id,kind,label,amount,category_id,entry_type,institution_other,loan_id)
            VALUES ($1,'expense',$2,100,$3,$4,$5,$6) RETURNING id
        """, plan_id, label, category_id, entry_type, institution, loan_id)

    first = await entry(plan, "Groceries 1", category, "general")
    second = await entry(plan, "Groceries 2", category, "general")
    outside = await entry(overlapping, "Other plan groceries", category, "general")
    savings = await entry(plan, "Saving", saving, "saving", institution="Test SACCO")
    loan_entry = await entry(plan, "Repayment", None, "loan_repayment", loan_id=loan)

    async def allocate(amount, *, category_id=None, linked=None, day=start, loan_id=None, loan_role=None):
        transaction = await pool.fetchval("""
            INSERT INTO transactions(account_id,amount,direction,currency,txn_date)
            VALUES ($1,$2,'out','KES',$3) RETURNING id
        """, account, amount, day)
        await pool.execute("""
            INSERT INTO allocations(transaction_id,category_id,amount,currency,original_amount,original_currency,
                                    money_plan_entry_id,loan_id,loan_role)
            VALUES ($1,$2,$3,'KES',$3,'KES',$4,$5,$6)
        """, transaction, category_id, amount, linked, loan_id, loan_role)

    await allocate(60, category_id=category, linked=first)
    await allocate(20, category_id=category)
    await allocate(11, category_id=category, linked=outside)
    await allocate(100, category_id=category, linked=second, day=end)
    await allocate(35, category_id=saving)
    await allocate(40, loan_id=loan, loan_role="overdraft_repayment", linked=loan_entry)
    await allocate(3, loan_id=loan, loan_role="charge")
    await allocate(5, loan_id=loan, loan_role="charge", day=end)

    summary = await client.get("/reports/budget-plans", params={"from": str(start), "to": str(start)})
    assert summary.status_code == 200, summary.text
    by_id = {row["id"]: row for row in summary.json()}
    assert set(by_id) == {str(plan), str(overlapping)}
    assert Decimal(by_id[str(plan)]["planned_money_out"]) == 400
    assert Decimal(by_id[str(plan)]["actual_money_out"]) == 100
    assert Decimal(by_id[str(overlapping)]["actual_money_out"]) == 11
    assert Decimal(by_id[str(plan)]["actual_money_in"]) == 0

    url = "/reports/plan-vs-actual"
    filters = {"plan_id": str(plan)}
    response = await client.get(url, params=filters)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["from_date"] == str(start)
    assert data["to_date"] == str(end - timedelta(days=1))
    assert Decimal(data["totals"]["spending"]["actual"]) == Decimal(94)
    rows = {row["id"]: row for row in data["entries"]}
    assert rows[str(first)]["actual"] == "60.00"
    assert rows[str(second)]["actual"] is None
    assert rows[str(savings)]["actual"] == "35.00"
    assert data["savings_by_institution"] == [
        {"institution": "Test SACCO", "planned": "100.00", "actual": "35.00", "difference": "-65.00"},
    ]
    row = data["loans"][0]
    assert row["loan_id"] == str(loan)
    assert Decimal(row["balance"]) == Decimal(160)
    assert Decimal(row["overdraft_charges"]) == Decimal(3)
    assert Decimal(row["actual_repayment"]) == Decimal(40)

    detail = await client.get(f"/money-plans/{plan}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["entry_actuals"] == {
        str(first): "60.00", str(savings): "35.00", str(loan_entry): "40.00",
    }

    csv_report = await client.get(f"{url}/export.csv", params=filters)
    assert csv_report.status_code == 200, csv_report.text
    csv_rows = list(csv.reader(io.StringIO(csv_report.text)))
    assert ["Entry", "Groceries 1", "100.00", "60.00", "-40.00", "KES"] in csv_rows
    pdf_report = await client.get(f"{url}/export.pdf", params=filters)
    assert pdf_report.status_code == 200, pdf_report.text
    assert pdf_report.content.startswith(b"%PDF")

    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: other)
    for suffix in ("", "/export.csv", "/export.pdf"):
        assert (await client.get(url + suffix, params=filters)).status_code == 404
