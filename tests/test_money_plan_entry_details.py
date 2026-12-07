import asyncio
import os
from uuid import uuid4

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app


@pytest.fixture
async def plan(monkeypatch):
    dsn = os.environ.get("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated test database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=3) as pool:
        owner, other, institution = uuid4(), uuid4(), uuid4()
        try:
            await pool.executemany(
                "INSERT INTO users(id,email,first_name,last_name,password_hash) VALUES ($1,$2,'A','B','x')",
                [(i, f"{i}@example.com") for i in (owner, other)],
            )
            await pool.execute("INSERT INTO institutions(id,type,name) VALUES ($1,'sacco',$2)", institution, str(institution))
            account_ids = []
            for user_id in (owner, other):
                account_ids.append(str(await pool.fetchval(
                    "INSERT INTO accounts(user_id,nickname,account_type,provider,account_number) "
                    "VALUES ($1,'My SACCO','sacco','QA',$2) RETURNING id", user_id, str(uuid4()),
                )))
            plan_id = await pool.fetchval(
                "INSERT INTO money_plans(user_id,period,starts_at,ends_at) VALUES ($1,'custom',now(),now()+interval '2 days') RETURNING id",
                owner,
            )
            monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: owner)
            monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: pool)
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                yield client, f"/money-plans/{plan_id}", pool, str(institution), account_ids
        finally:
            await pool.execute("DELETE FROM users WHERE id=ANY($1::uuid[])", [owner, other])
            await pool.execute("DELETE FROM institutions WHERE id=$1", institution)


SAVING = dict(kind="expense", entry_type="saving", amount="400.00", label="Savings")


async def test_saving_round_trip_and_historical_references(plan):
    client, url, pool, institution, (account, other) = plan
    details = dict(institution_id=institution, product_name="Member deposits", account_id=account, expected_date="2027-01-15")
    response = await client.post(url + "/entries", json=SAVING | details)
    assert response.status_code == 201
    entry = response.json()
    assert all(entry.get(k) == v for k, v in details.items())
    row_url = url + "/entries/" + entry["id"]
    assert (await client.patch(row_url, json={"account_id": other, "amount": "1"})).status_code == 422
    assert (await client.patch(row_url, json={"institution_other": "Another SACCO"})).status_code == 422
    await pool.execute("UPDATE institutions SET retired_at=now() WHERE id=$1", institution)
    await pool.execute("UPDATE accounts SET is_active=false WHERE id=$1", account)
    assert (await client.patch(row_url, json={"note": "Recurring"})).status_code == 200
    detail = (await client.get(url)).json()
    saved = detail["entries"][0]
    assert saved["institution_name"] == institution and saved["account_name"] == "My SACCO"
    assert saved["product_name"] == "Member deposits" and detail["summary"]["savings"] == "400.00"
    ledger = await pool.fetchval(
        """INSERT INTO accounts(user_id,nickname,account_type,provider,account_number)
           SELECT user_id,'Loan ledger','loan','QA',$2 FROM accounts WHERE id=$1 RETURNING id""", account, str(uuid4()),
    )
    for fields in ({"account_id": str(ledger)}, {"institution_id": institution}, {"account_id": account}, {"account_id": other},
                   {"institution_id": str(uuid4())}, {"account_id": str(uuid4())}):
        assert (await client.post(url + "/entries", json=SAVING | fields)).status_code == 422
    updated = (await client.patch(row_url, json={"institution_id": None, "institution_other": " Other SACCO ", "account_id": None})).json()
    assert updated["institution_other"] == "Other SACCO" and updated["account_id"] is None
    # A type change discards the details which do not apply to a general expense.
    general = (await client.patch(row_url, json={"entry_type": "general"})).json()
    assert general["product_name"] is general["institution_other"] is None
    assert general["expected_date"] == "2027-01-15"


async def test_loan_details_and_type_validation(plan):
    client, url, _, institution, (account, _) = plan
    loan = SAVING | dict(entry_type="loan_repayment", institution_other="My lender",
                         loan_outstanding="1200.25", loan_end_date="2027-02-01")
    for invalid in ({"loan_outstanding": "-0.01"}, {"loan_outstanding": "1.005"},
                    {"institution_id": institution}, {"entry_type": "saving"}, {"entry_type": "general"}):
        assert (await client.post(url + "/entries", json=loan | invalid)).status_code == 422
    new = await client.post(url + "/entries", json=loan)
    assert new.status_code == 201
    row_url = url + "/entries/" + new.json()["id"]
    revised = (await client.patch(row_url, json={"loan_end_date": None})).json()
    assert revised["loan_outstanding"] == "1200.25" and revised["loan_end_date"] is None
    assert (await client.patch(row_url, json={"entry_type": "saving", "loan_outstanding": "2"})).status_code == 422
    updated = (await client.patch(row_url, json={"entry_type": "saving", "account_id": account})).json()
    assert updated["loan_outstanding"] is None and updated["account_id"] == account
    assert updated["institution_other"] == "My lender"


async def _loan(pool, account, *, kind="loan", currency="KES", instalment=None):
    return str(await pool.fetchval(
        """INSERT INTO loans_all(user_id, linked_account_id, kind, lender_other, currency, amount, instalment)
           SELECT user_id,id,$2,'Community lender',$3,1600,$4 FROM accounts WHERE id=$1 RETURNING id""",
        account, kind, currency, instalment,
    ))


async def test_linked_repayment_prefills_and_preserves_snapshots(plan):
    client, url, pool, _, (account, _) = plan
    loan = await _loan(pool, account, instalment=200)
    initial_loans = (await client.get("/loans")).json()
    repayment = dict(kind="expense", entry_type="loan_repayment", label="January repayment", loan_id=loan)
    response = await client.post(url + "/entries", json=repayment)
    assert response.status_code == 201, response.text
    entry = response.json()
    assert entry["loan_id"] == loan and entry["loan_outstanding"] == "1600.00" and entry["amount"] == "200.00"
    row_url = url + "/entries/" + entry["id"]
    edited = (await client.patch(row_url, json={"amount": "175.25"})).json()
    assert edited["loan_outstanding"] == "1600.00" and edited["amount"] == "175.25"
    assert (await client.get("/loans")).json() == initial_loans
    await pool.execute("UPDATE loans_all SET status='paid_off' WHERE id=$1", loan)
    assert (await client.patch(row_url, json={"note": "Previously scheduled"})).status_code == 200
    assert (await client.post(url + "/entries", json=repayment)).status_code == 422
    await pool.execute("UPDATE loans_all SET deleted_at=now() WHERE id=$1", loan)
    detail = (await client.get(url)).json()
    saved = detail["entries"][0]
    assert saved["loan_id"] == loan and saved["loan_lender_name"] == "Community lender" and saved["loan_kind"] == "loan"
    assert saved["loan_outstanding"] == "1600.00" and detail["summary"]["loan_repayments"] == "175.25"
    updated = (await client.patch(row_url, json={"loan_id": None, "institution_other": "Manual lender"})).json()
    assert updated["loan_id"] is None and updated["institution_other"] == "Manual lender"


async def test_loan_selection_eligibility_and_defaults_on_switch(plan):
    client, url, pool, _, (account, other) = plan
    loan = await _loan(pool, account, instalment=110)
    overdraft = await _loan(pool, account, kind="overdraft")
    foreign = await _loan(pool, other)
    usd = await _loan(pool, account, currency="USD")
    payload = dict(kind="expense", entry_type="loan_repayment", label="January", amount="20", institution_other="Manual")
    entry = (await client.post(url + "/entries", json=payload)).json()
    row_url = url + "/entries/" + entry["id"]
    for change in ({"loan_id": foreign}, {"loan_id": usd}, {"loan_id": str(uuid4())},
                   {"loan_id": loan, "institution_other": "Other lender"}, {"loan_id": loan, "entry_type": "saving"}):
        assert (await client.patch(row_url, json=change)).status_code == 422
    assert (await client.get(url)).json()["entries"][0]["institution_other"] == "Manual"
    linked = (await client.patch(row_url, json={"loan_id": loan})).json()
    assert linked["loan_id"] == loan and linked["institution_other"] is None
    assert linked["amount"] == "110.00" and linked["loan_outstanding"] == "1600.00"
    with_override = await client.patch(row_url, json={"loan_id": overdraft, "amount": "43.25", "loan_outstanding": None})
    assert with_override.status_code == 200
    assert with_override.json()["amount"] == "43.25" and with_override.json()["loan_outstanding"] is None
    assert (await client.get(url)).json()["entries"][0]["loan_kind"] == "overdraft"
    assert (await client.patch(row_url, json={"entry_type": "general"})).json()["loan_id"] is None
    repayment = dict(kind="expense", entry_type="loan_repayment", label="January")
    assert (await client.post(url + "/entries", json=repayment | {"loan_id": overdraft})).status_code == 422
    await pool.execute(
        "UPDATE loans_all SET instalment=NULL, repayment_frequency='once', repayment_date=CURRENT_DATE WHERE id=$1",
        loan,
    )
    one_off = await client.post(url + "/entries", json=repayment | {"loan_id": loan})
    assert one_off.status_code == 201
    assert one_off.json()["amount"] == "1600.00"


async def test_changing_currency_and_linking_share_the_same_plan_lock(plan):
    client, url, pool, _, (account, _) = plan
    loan = await _loan(pool, account, instalment=200)
    line = dict(kind="expense", entry_type="loan_repayment", label="Loan", loan_id=loan)
    created, changed = await asyncio.gather(
        client.post(url + "/entries", json=line), client.patch(url, json={"currency": "USD"}),
    )
    assert (created.status_code, changed.status_code) in {(201, 409), (422, 200)}
    if changed.status_code == 200:
        assert (await client.patch(url, json={"currency": "KES"})).status_code == 200
        created = await client.post(url + "/entries", json=line)
    assert created.status_code == 201
    assert (await client.patch(url, json={"currency": "USD", "name": "rejected"})).status_code == 409
    assert (await client.get(url)).json()["currency"] == "KES"
    assert (await client.patch(url + "/entries/" + created.json()["id"], json={"loan_id": None})).status_code == 200
    assert (await client.patch(url, json={"currency": "USD"})).status_code == 200
