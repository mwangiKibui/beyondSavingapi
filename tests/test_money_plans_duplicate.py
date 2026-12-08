import asyncio
import os
from uuid import uuid4

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app

FEBRUARY = dict(period="monthly", starts_at="2027-02-01T00:00:00+03:00", ends_at="2027-03-01T00:00:00+03:00")


@pytest.fixture
async def planner(monkeypatch):
    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated test database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=4) as pool:
        owner, other = uuid4(), uuid4()
        try:
            await pool.executemany(
                "INSERT INTO users(id,email,first_name,last_name,password_hash) VALUES ($1,$2,'A','B','x')",
                [(i, f"{i}@example.com") for i in (owner, other)],
            )
            plan_id = await pool.fetchval("""
                INSERT INTO money_plans(user_id,name,currency,period,starts_at,ends_at)
                VALUES ($1,'January','USD','monthly','2027-01-01T00:00:00+03','2027-02-01T00:00:00+03')
                RETURNING id""", owner)
            monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: pool)
            monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: owner)
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                yield client, pool, owner, other, f"/money-plans/{plan_id}"
        finally:
            await pool.execute("DELETE FROM users WHERE id=ANY($1::uuid[])", [owner, other])


async def test_copy_preserves_planning_details_and_refreshes_only_live_balances(planner):
    client, pool, owner, _, url = planner
    account = await pool.fetchval("""
        INSERT INTO accounts(user_id,nickname,account_type,provider,account_number)
        VALUES ($1,'Savings','sacco','QA',$2) RETURNING id""", owner, str(uuid4()))
    category = await pool.fetchval("INSERT INTO categories(user_id,type,name) VALUES ($1,'expense','Travel') RETURNING id", owner)
    loan = await pool.fetchval("""
        INSERT INTO loans_all(user_id,linked_account_id,kind,lender_other,currency,amount,instalment)
        VALUES ($1,$2,'loan','Neighbour','USD',1000,40) RETURNING id""", owner, account)
    lines = [
        dict(kind="income", label="Salary", amount="900", expected_date="2027-01-31"),
        dict(kind="expense", label="Bus", amount="35", category_id=str(category), note="Daily route"),
        dict(kind="expense", entry_type="saving", label="Rainy day", amount="100", institution_other="SACCO",
             account_id=str(account), product_name="Shares"),
        dict(kind="expense", entry_type="loan_repayment", label="Tracked", loan_id=str(loan), loan_outstanding="975"),
        dict(kind="expense", entry_type="loan_repayment", label="Manual", amount="15", institution_other="Family",
             loan_outstanding="240", loan_end_date="2027-10-15"),
    ]
    for line in lines:
        response = await client.post(url + "/entries", json=line)
        assert response.status_code == 201, response.text
    await pool.execute("UPDATE money_plans SET started_at=now() WHERE user_id=$1", owner)
    before = (await client.get(url)).json()
    loans_before = (await client.get("/loans")).json()

    response = await client.post(url + "/duplicate", json={**FEBRUARY, "name": " February "})
    assert response.status_code == 201, response.text
    result = response.json()
    copy_url = "/money-plans/" + result["id"]
    assert result["id"] != before["id"] and result["name"] == "February"
    assert result["status"] == "draft" and result["started_at"] is None and result["currency"] == "USD"
    assert result["entry_count"] == len(lines) and result["summary"] == before["summary"]
    copied = (await client.get(copy_url)).json()["entries"]
    for old, new in zip(before["entries"], copied, strict=True):
        assert new["id"] != old["id"] and new["plan_id"] == result["id"]
        updated = {"expected_date": "2027-02-28"} if old["label"] == "Salary" else {}
        if old["label"] == "Tracked":
            updated["loan_outstanding"] = "1000.00"
        for key in old.keys() - {"id", "plan_id", "created_at", "updated_at"}:
            assert new[key] == updated.get(key, old[key]), key
    assert (await client.patch(copy_url + "/entries/" + copied[0]["id"], json={"amount": "150"})).status_code == 200
    assert (await client.get(url)).json() == before
    assert (await client.get("/loans")).json() == loans_before


async def test_retries_share_one_draft_and_a_second_request_cannot_duplicate_its_window(planner):
    client, pool, owner, _, url = planner
    assert (await client.post(url + "/entries", json=dict(kind="income", label="Salary", amount="200"))).status_code == 201
    data = {**FEBRUARY, "request_id": str(uuid4())}
    first, second = await asyncio.gather(*(client.post(url + "/duplicate", json=data) for _ in range(2)))
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json() and first.json()["entry_count"] == 1
    fresh = await client.post(url + "/duplicate", json=FEBRUARY)
    assert fresh.status_code == 409 and "already have a plan" in fresh.json()["detail"]
    assert await pool.fetchval("SELECT count(*) FROM money_plans WHERE user_id=$1", owner) == 2


async def test_copy_only_includes_selected_entries_in_source_order(planner):
    client, _, _, _, url = planner
    entries = []
    for label, amount in (("Wages", "200"), ("Rent", "100"), ("Bonus", "50")):
        response = await client.post(url + "/entries", json={
            "kind": "expense" if label == "Rent" else "income", "label": label, "amount": amount,
        })
        assert response.status_code == 201, response.text
        entries.append(response.json())

    response = await client.post(url + "/duplicate", json={
        **FEBRUARY, "entry_ids": [entries[2]["id"], entries[0]["id"]],
    })
    assert response.status_code == 201, response.text
    copy = (await client.get("/money-plans/" + response.json()["id"])).json()
    assert [entry["label"] for entry in copy["entries"]] == ["Wages", "Bonus"]
    assert copy["summary"]["income"] == "250.00"
    assert len((await client.get(url)).json()["entries"]) == 3

    empty = await client.post(url + "/duplicate", json={**FEBRUARY, "ends_at": "2027-02-08T00:00:00+03:00", "entry_ids": []})
    assert empty.status_code == 201, empty.text
    assert empty.json()["entry_count"] == 0


async def test_copy_with_unavailable_entries_does_not_leave_partial_plan(planner):
    client, pool, owner, _, url = planner
    entry = await client.post(url + "/entries", json={"kind": "income", "label": "Wages", "amount": "200"})
    assert entry.status_code == 201, entry.text
    response = await client.post(url + "/duplicate", json={
        **FEBRUARY, "entry_ids": [entry.json()["id"], str(uuid4())],
    })
    assert response.status_code == 409, response.text
    assert await pool.fetchval("SELECT count(*) FROM money_plans WHERE user_id=$1", owner) == 1


async def test_duplicate_checks_owner_and_window(planner, monkeypatch):
    client, pool, owner, other, url = planner
    assert (await client.post(url + "/duplicate", json={**FEBRUARY, "ends_at": FEBRUARY["starts_at"]})).status_code == 422
    assert (await client.post(url + "/duplicate", json={**FEBRUARY, "time_zone": "Not/AZone"})).status_code == 422
    monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: other)
    assert (await client.post(url + "/duplicate", json=FEBRUARY)).status_code == 404
    assert await pool.fetchval("SELECT count(*) FROM money_plans WHERE user_id=$1", other) == 0


async def test_unavailable_loan_keeps_historical_snapshot_and_paid_off_loan_uses_zero(planner):
    client, pool, owner, _, url = planner
    account = await pool.fetchval("""
        INSERT INTO accounts(user_id,nickname,account_type,provider,account_number)
        VALUES ($1,'Savings','sacco','QA',$2) RETURNING id""", owner, str(uuid4()))
    for label in ("Deleted", "Paid off"):
        loan = await pool.fetchval("""
            INSERT INTO loans_all(user_id,linked_account_id,kind,lender_other,currency,amount,instalment)
            VALUES ($1,$2,'loan','Former lender','USD',150,10) RETURNING id""", owner, account)
        line = dict(kind="expense", entry_type="loan_repayment", label=label, loan_id=str(loan), loan_outstanding="99")
        assert (await client.post(url + "/entries", json=line)).status_code == 201
        if label == "Deleted":
            await pool.execute("UPDATE loans_all SET deleted_at=now() WHERE id=$1", loan)
        else:
            await pool.execute("UPDATE loans_all SET status='paid_off' WHERE id=$1", loan)
    result = await client.post(url + "/duplicate", json=FEBRUARY)
    assert result.status_code == 201
    rows = (await client.get("/money-plans/" + result.json()["id"])).json()["entries"]
    assert [r["loan_outstanding"] for r in rows] == ["99.00", "0.00"]
    assert all(r["loan_id"] and r["loan_lender_name"] == "Former lender" and r["amount"] == "10.00" for r in rows)


async def test_copy_uses_local_calendar_and_clamps_to_a_shorter_custom_window(planner):
    client, _, _, _, url = planner
    assert (await client.patch(url, json={
        "starts_at": "2027-01-01T08:00:00Z", "ends_at": "2027-02-01T08:00:00Z",
    })).status_code == 200
    for scheduled in ["2027-01-01", "2027-01-02", "2027-01-20"]:
        assert (await client.post(url + "/entries", json={
            "kind": "expense", "label": "Bill", "amount": "10", "expected_date": scheduled,
        })).status_code == 201
    result = await client.post(url + "/duplicate", json={
        "period": "custom", "starts_at": "2027-03-13T08:00:00Z", "ends_at": "2027-03-16T07:00:00Z",
        "time_zone": "America/Los_Angeles",
    })
    assert result.status_code == 201
    copy = (await client.get("/money-plans/" + result.json()["id"])).json()
    assert [line["expected_date"] for line in copy["entries"]] == ["2027-03-13", "2027-03-14", "2027-03-15"]


async def test_failed_copy_rolls_back_and_can_retry(planner, monkeypatch):
    from app.repositories import money_plans

    client, pool, owner, _, url = planner
    data = {**FEBRUARY, "request_id": str(uuid4())}

    async def fail_read(*args, **kwargs):
        raise RuntimeError("Balance lookup failed")

    with monkeypatch.context() as patch:
        patch.setattr(money_plans, "get_loan_balances", fail_read)
        failed = await client.post(url + "/duplicate", json=data)
        assert failed.status_code == 500 and "Balance lookup" not in failed.text
    assert await pool.fetchval("SELECT count(*) FROM money_plans WHERE user_id=$1", owner) == 1
    retry = await client.post(url + "/duplicate", json=data)
    assert retry.status_code == 201 and retry.json()["entry_count"] == 0


async def test_clearing_copy_name_uses_window_title_and_preserves_source(planner):
    client, _, _, _, source = planner
    result = await client.post(source + "/duplicate", json={**FEBRUARY, "name": None})
    assert result.status_code == 201
    assert result.json()["name"] is None
    assert (await client.get(source)).json()["name"] == "January"


async def test_copy_selected_alerts_requires_a_matching_copied_expense(planner):
    client, pool, owner, _, url = planner
    categories = []
    entries = []
    for name in ("Travel", "Food", "Rent"):
        category = str(await pool.fetchval(
            "INSERT INTO categories(user_id,type,name) VALUES ($1,'expense',$2) RETURNING id", owner, name,
        ))
        categories.append(category)
        entry = await client.post(url + "/entries", json={
            "kind": "expense", "label": name, "amount": "35", "category_id": category,
        })
        assert entry.status_code == 201
        entries.append(entry.json()["id"])
    saved = await client.patch(url, json={
        "alert_category_ids": categories,
        "alert_level_templates": {"app": {"80": "Approaching {cap}", "100": "At {cap}"}, "email": {"80": "Near {cap}"}},
    })
    assert saved.status_code == 200

    request = {
        **FEBRUARY, "entry_ids": entries[:2], "request_id": str(uuid4()),
        "alerts": {"category_ids": [categories[0], categories[2]], "levels": {"app": ["80"]}},
    }
    result = await client.post(url + "/duplicate", json=request)
    assert result.status_code == 201, result.text
    copied = (await client.get("/money-plans/" + result.json()["id"])).json()
    assert copied["alert_category_ids"] == [categories[0]]
    assert copied["alert_level_templates"] == {"app": {"80": "Approaching {cap}"}}
    retry = await client.post(url + "/duplicate", json=request)
    assert retry.status_code == 201 and retry.json()["id"] == result.json()["id"]

    empty = await client.post(url + "/duplicate", json={**request, "ends_at": "2027-02-08T00:00:00+03:00", "entry_ids": [], "request_id": str(uuid4())})
    assert empty.status_code == 201
    empty_details = (await client.get("/money-plans/" + empty.json()["id"])).json()
    assert empty_details["alert_category_ids"] == [] and empty_details["alert_level_templates"] == {}

    stale = await client.post(url + "/duplicate", json={
        **request, "ends_at": "2027-02-04T00:00:00+03:00", "request_id": str(uuid4()),
        "alerts": {"category_ids": [categories[0]], "levels": {"app": ["90"]}},
    })
    assert stale.status_code == 409 and "selected entries or alerts" in stale.json()["detail"]
    assert await pool.fetchval("SELECT count(*) FROM money_plans WHERE user_id=$1", owner) == 3
