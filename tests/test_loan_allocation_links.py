"""Allocation contracts, including tests with real SQL on a migrated LOANS_TEST_DATABASE_URL."""
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import asyncpg
import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.category_applies import ApplyGroupRequest, check_choice
from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app
from app.repositories.categories import seed_default_categories
from app.services.allocations import AllocationRejected
from app.services.loan_allocations import LoanLink, validate_link


def test_loan_link_requires_a_pair_and_an_appropriate_allocation_choice():
    with pytest.raises(ValidationError):
        LoanLink(loan_id=uuid4())
    with pytest.raises(ValidationError):
        LoanLink(loan_role="repayment")
    choice = ApplyGroupRequest(transaction_ids=[uuid4()], kind="saving", loan_id=uuid4(), loan_role="repayment")
    with pytest.raises(HTTPException) as err:
        check_choice(choice)
    assert err.value.status_code == 422


@pytest.mark.parametrize("loan,role,row", [
    ({"currency": "USD"}, "repayment", {}),
    ({}, "payout", {}),
    ({"kind": "overdraft"}, "repayment", {}),
    ({}, "overdraft_repayment", {}),
    ({"status": "closed"}, "repayment", {}),
    ({}, "repayment", {"account_type": "loan"}),
    ({}, "repayment", {"sub_ledger_role": "loan"}),
])
def test_incompatible_payment(loan, role, row):
    with pytest.raises(AllocationRejected):
        validate_link({"status": "active", "kind": "loan", "currency": "KES", **loan}, role,
                      {"direction": "out", "currency": "KES", **row})


@pytest.fixture
async def loan_client():
    dsn = os.environ.get("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL for the PostgreSQL integration")
    conn = await asyncpg.connect(dsn)

    class LocalPool:
        @asynccontextmanager
        async def acquire(self):
            yield conn

        def __getattr__(self, key):
            return getattr(conn, key)

    original = app.dependency_overrides.copy()
    tx = conn.transaction()
    await tx.start()
    try:
        user = await conn.fetchval("""INSERT INTO users(email,first_name,last_name,password_hash)
                                     VALUES($1,'Loan','Test','unusable') RETURNING id""", f"link-{uuid4()}@example.com")
        await seed_default_categories(conn, user_id=user)
        app.dependency_overrides[get_pool] = LocalPool
        app.dependency_overrides[get_current_user_id] = lambda: user
        cash, ledger = [
            await conn.fetchval("""INSERT INTO accounts(user_id,account_type,nickname,account_number)
                                   VALUES($1,$2,'Test',$3) RETURNING id""", user, kind, str(uuid4()))
            for kind in ("bank", "loan")
        ]
        loan = await conn.fetchval("""INSERT INTO loans_all(user_id,kind,amount,lender_other,ledger_account_id)
                                      VALUES($1,'loan',60000,'Test lender',$2) RETURNING id""", user, ledger)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, conn, user, str(loan), cash, ledger
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(original)
        await tx.rollback()
        await conn.close()


async def payment(conn, account, *, direction="out", currency="KES"):
    return str(await conn.fetchval(
        """INSERT INTO transactions(account_id,amount,direction,currency,txn_date,description)
           VALUES($1,5000,$2,$3,CURRENT_DATE,'Bank payment') RETURNING id""", account, direction, currency))


async def test_borrowed_splits_remember_type_without_a_loan(loan_client):
    client, conn, _, loan, cash, _ = loan_client
    tid = await payment(conn, cash, direction="in")
    path = f"/transactions/{tid}/allocations"
    splits = [{"kind": "borrowed", "amount": 1100}, {"amount": 900},
              {"amount": 2000, "loan_id": loan, "loan_role": "payout"}]
    result = await client.post(path, json={"allocations": splits})
    assert result.status_code == 201, result.text
    allocations = {a["original_amount"]: a for a in result.json()["allocations"]}
    assert allocations[1100]["loan_role"] == "payout" and allocations[1100]["loan_id"] is None
    assert not allocations[900]["loan_role"]
    assert allocations[2000]["loan_role"] == "payout"
    item = allocations[1100]
    edit = await client.patch(f"{path}/{item['id']}", json={"note": "first payout"})
    assert edit.status_code == 200, edit.text
    assert next(a for a in edit.json()["allocations"] if a["id"] == item["id"])["loan_role"] == "payout"
    # Only the rest of this mixed credit is income (900 filed + 1000 still open).
    report = await client.get("/reports", params={"currency": "KES"})
    assert report.status_code == 200, report.text
    assert float(report.json()["total_in"]) == 1900
    today = str(await conn.fetchval("SELECT CURRENT_DATE"))
    dashboard = await client.get("/dashboard", params={"from": today, "to": today, "currency": "KES"})
    assert dashboard.status_code == 200, dashboard.text
    assert float(dashboard.json()["total_in"]) == 1900
    out = await payment(conn, cash)
    assert (await client.post(f"/transactions/{out}/allocations", json={"allocations": splits[:1]})).status_code == 422


async def test_borrowed_group_replacement_keeps_the_old_decision_if_invalid(loan_client):
    client, conn, _, loan, cash, _ = loan_client
    credit = await payment(conn, cash, direction="in")
    group = {"transaction_ids": [credit], "kind": "borrowed"}
    saved = await client.post("/category-applies", json={"groups": [group]})
    assert saved.status_code == 201, saved.text
    previous = saved.json()["groups"][0]["apply_id"]
    change = {**group, "replace": True, "previous_apply_id": previous, "loan_role": "payout"}
    bad = await client.post("/category-applies", json={"groups": [{**change, "loan_id": str(uuid4())}]})
    assert bad.status_code == 422, bad.text
    assert str(await conn.fetchval("SELECT apply_id FROM allocations WHERE transaction_id=$1", credit)) == previous
    linked = await client.post("/category-applies", json={"groups": [{**change, "loan_id": loan}]})
    assert linked.status_code == 201, linked.text
    row = (await client.get(f"/transactions/{credit}")).json()["allocations"][0]
    assert row["loan_id"] == loan and row["loan_role"] == "payout"
    assert float((await client.get("/loans")).json()["items"][0]["balance"]) == 60000


async def test_link_imported_borrowed_rows_without_losing_handling_on_failure(loan_client):
    client, conn, _, loan, cash, _ = loan_client
    credit = await payment(conn, cash, direction="in")
    await conn.execute("UPDATE transactions SET handled_as='loan', handled_reason='Imported payout' WHERE id=$1", credit)
    historic = (await client.get("/reports", params={"currency": "KES"})).json()
    assert float(historic["total_in"]) == 0
    group = {"transaction_ids": [credit], "kind": "borrowed", "replace": True, "loan_role": "payout"}
    bad = await client.post("/category-applies", json={"groups": [{**group, "loan_id": str(uuid4())}]})
    assert bad.status_code == 422, bad.text
    assert await conn.fetchval("SELECT handled_as FROM transactions WHERE id=$1", credit) == "loan"
    saved = await client.post("/category-applies", json={"groups": [{**group, "loan_id": loan}]})
    assert saved.status_code == 201, saved.text
    assert saved.json()["groups"][0]["loan_id"] == loan


async def test_manual_repayment_without_link_uses_default_category(loan_client):
    client, conn, _, loan, cash, _ = loan_client
    debit = await payment(conn, cash)
    result = await client.put(f"/transactions/{debit}/allocation", json={"kind": "loan_repayment"})
    assert result.status_code == 200, result.text
    allocation, = result.json()["allocations"]
    assert allocation["category_name"] == "Loan Repayment" and allocation["loan_id"] is None
    tracked, = (await client.get("/loans")).json()["items"]
    assert tracked["id"] == loan and float(tracked["balance"]) == 60000


async def test_group_apply_links_once_filters_candidates_and_undo_restores_balance(loan_client):
    client, conn, _, loan, cash, ledger = loan_client
    first = await payment(conn, cash)
    other_currency = await payment(conn, cash, currency="USD")
    await payment(conn, cash, direction="in")
    await payment(conn, ledger)
    params = {"repayment_for_loan_id": loan, "search": "Bank"}
    choices = (await client.get("/transactions", params=params)).json()
    assert choices["total"] == 1 and choices["items"][0]["id"] == first

    def group(tid):
        return {"transaction_ids": [tid], "kind": "loan_repayment", "loan_id": loan, "loan_role": "repayment"}

    bad = await client.post("/category-applies", json={"groups": [group(first), group(other_currency)]})
    assert bad.status_code == 422, bad.text
    assert not await conn.fetchval("SELECT EXISTS(SELECT FROM allocations WHERE transaction_id=$1)", first)
    saved = await client.post("/category-applies", json={"groups": [group(first)]})
    assert saved.status_code == 201, saved.text
    apply_id = saved.json()["groups"][0]["apply_id"]
    assert (await client.post("/category-applies", json={"groups": [group(first)]})).status_code == 409
    row = (await client.get(f"/transactions/{first}")).json()
    allocation, = row["allocations"]
    assert allocation["category_name"] == "Loan Repayment"
    assert allocation["loan_id"] == loan and allocation["loan_role"] == "repayment"
    assert not allocation["excluded_from_income_and_spending"]
    assert float((await client.get("/loans")).json()["items"][0]["balance"]) == 55000
    assert (await client.get("/transactions", params=params)).json()["total"] == 0
    rejected = await client.post("/category-applies", json={"groups": [
        {**group(first), "previous_apply_id": apply_id, "replace": True, "loan_id": str(uuid4())}]})
    assert rejected.status_code == 422
    assert (await client.get(f"/transactions/{first}")).json()["allocations"][0]["id"] == allocation["id"]
    replaced = await client.post("/category-applies", json={"groups": [
        {**group(first), "previous_apply_id": apply_id, "replace": True}]})
    assert replaced.status_code == 201, replaced.text
    assert (await client.delete(f"/category-applies/{apply_id}")).status_code == 409
    apply_id = replaced.json()["groups"][0]["apply_id"]
    assert (await client.delete(f"/category-applies/{apply_id}")).is_success
    assert float((await client.get("/loans")).json()["items"][0]["balance"]) == 60000


async def test_split_bulk_edit_and_role_exclusions(loan_client):
    client, conn, _, loan, cash, _ = loan_client
    debit, debit2, credit = await payment(conn, cash), await payment(conn, cash), await payment(conn, cash, direction="in")
    link = {"loan_id": loan, "loan_role": "repayment"}
    path = f"/transactions/{debit}/allocations"
    invalid = await client.post(path, json={"allocations": [{**link, "loan_id": str(uuid4()), "amount": 100}]})
    assert invalid.status_code == 422
    saved = await client.post(path, json={"allocations": [{**link, "amount": 1000}, {"amount": 300}]})
    assert saved.status_code == 201, saved.text
    allocation, = [a for a in saved.json()["allocations"] if a["loan_id"]]
    assert allocation["original_amount"] == 1000 and allocation["category_name"] == "Loan Repayment"
    edited = await client.patch(f"{path}/{allocation['id']}", json={"loan_id": None, "loan_role": None})
    assert edited.status_code == 200, edited.text
    assert not any(a["loan_id"] for a in edited.json()["allocations"])
    mapped = {"allocations": [{"transaction_id": debit2, **link},
                              {"transaction_id": credit, "loan_id": loan, "loan_role": "payout"}]}
    saved = await client.post("/transactions/bulk-allocate", json=mapped)
    assert saved.status_code == 201, saved.text
    paid = (await client.get(f"/transactions/{credit}")).json()["allocations"][0]
    assert paid["loan_role"] == "payout" and paid["excluded_from_income_and_spending"]
    assert float((await client.get("/loans")).json()["items"][0]["balance"]) == 55000


async def test_plain_split_racing_linked_review_cannot_allocate_twice(monkeypatch):
    import asyncio
    from app.repositories.transactions import lock_allocation_rows

    dsn = os.environ.get("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL for the PostgreSQL concurrency test")
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3)
    user = uuid4()
    old = app.dependency_overrides.copy()
    try:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("""INSERT INTO users(id,email,first_name,last_name,password_hash)
                                  VALUES($1,$2,'Test','Race','unusable')""", user, f"race-{user}@example.com")
            await seed_default_categories(conn, user_id=user)
            cash, ledger = [
                await conn.fetchval("""INSERT INTO accounts(user_id,account_type,nickname,account_number)
                                       VALUES($1,$2,'Test',$3) RETURNING id""", user, kind, str(uuid4()))
                for kind in ("bank", "loan")
            ]
            loan = await conn.fetchval("""INSERT INTO loans_all(user_id,kind,amount,lender_other,ledger_account_id)
                                          VALUES($1,'loan',60000,'Test lender',$2) RETURNING id""", user, ledger)
            tid = await payment(conn, cash)
        app.dependency_overrides[get_pool] = lambda: pool
        app.dependency_overrides[get_current_user_id] = lambda: user
        # Hold the row until both independent API requests have reached the lock.
        arrived = asyncio.Event()
        waiters = 0

        async def lock(conn, **kwargs):
            nonlocal waiters
            waiters += 1
            if waiters == 2:
                arrived.set()
            await lock_allocation_rows(conn, **kwargs)

        monkeypatch.setattr("app.api.transactions.lock_allocation_rows", lock)
        monkeypatch.setattr("app.repositories.payee_groups.lock_allocation_rows", lock)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            async with pool.acquire() as blocker, blocker.transaction():
                await blocker.execute("SELECT id FROM transactions WHERE id=$1 FOR UPDATE", tid)
                requests = asyncio.gather(
                    client.post(f"/transactions/{tid}/allocations", json={"allocations": [{"amount": 5000}]}),
                    client.post("/category-applies", json={"groups": [{
                        "kind": "loan_repayment", "loan_id": str(loan), "loan_role": "repayment", "transaction_ids": [tid],
                    }]}),
                )
                await asyncio.wait_for(arrived.wait(), 10)
            responses = await requests
            assert sum(r.status_code == 201 for r in responses) == 1
            assert all(r.status_code in (201, 409, 422) for r in responses)
            assert await pool.fetchval("SELECT SUM(original_amount) FROM allocations WHERE transaction_id=$1", tid) == 5000
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(old)
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("DELETE FROM allocations WHERE transaction_id IN (SELECT t.id FROM transactions t "
                               "JOIN accounts a ON a.id=t.account_id WHERE a.user_id=$1)", user)
            await conn.execute("DELETE FROM loans_all WHERE user_id=$1", user)
            await conn.execute("DELETE FROM users WHERE id=$1", user)
        await pool.close()


async def test_zero_fuliza_opening_and_reactivation(loan_client):
    client, conn, _, _, account, _ = loan_client
    await conn.execute("UPDATE accounts SET account_type = 'mobile_money', provider = 'M-Pesa' WHERE id = $1", account)
    as_of = await conn.fetchval("SELECT CURRENT_DATE - 2")
    terms = {"kind": "overdraft", "lender_other": "Fuliza", "linked_account_id": str(account), "amount": "1000",
             "tracking_mode": "existing", "opening_balance": "0.00", "opening_balance_date": as_of.isoformat()}
    first = await client.post("/loans", json=terms)
    assert first.status_code == 201, first.text
    facility_id = first.json()["id"]
    assert first.json()["opening_balance"] == "0.00"
    assert await conn.fetchval("SELECT count(*) FROM transactions WHERE account_id = $1", account) == 0
    for days, amount in [(0, 300), (1, 75)]:
        row = await conn.fetchval(
            """INSERT INTO transactions(account_id, amount, direction, currency, txn_date)
               VALUES ($1, $2, 'in', 'KES', $3::date + $4::int) RETURNING id""", account, amount, as_of, days)
        await conn.execute(
            """INSERT INTO allocations(transaction_id, loan_id, loan_role, original_amount, original_currency, amount, currency)
               VALUES ($1, $2, 'payout', $3, 'KES', $3, 'KES')""", row, facility_id, amount)
    overdraft, = (await client.get("/loans?kind=overdraft")).json()["items"]
    assert float(overdraft["balance"]) == 75
    assert (await client.post("/loans", json=terms)).status_code == 409
    assert (await client.patch(f"/loans/{facility_id}", json={"status": "closed"})).status_code == 200
    assert (await client.post("/loans", json=terms)).status_code == 201
    assert (await client.patch(f"/loans/{facility_id}", json={"status": "active"})).status_code == 409


async def _parsed_upload(conn, account, *lines):
    import_id = await conn.fetchval(
        """INSERT INTO statement_imports (account_id, file_name, storage_key, status)
           VALUES ($1, 'redacted.pdf', $2, 'parsed') RETURNING id""", account, str(uuid4())
    )
    transaction_ids = []
    for description, direction, amount in lines:
        transaction_ids.append(await conn.fetchval(
            """INSERT INTO transactions
                   (account_id, import_id, source, amount, direction, currency, txn_date, description)
               VALUES ($1, $2, 'statement', $3, $4, 'KES', CURRENT_DATE, $5) RETURNING id""",
            account, import_id, amount, direction, description,
        ))
    return import_id, transaction_ids


async def test_import_confirmation_remembers_loan_and_rejects_foreign_links(loan_client):
    client, conn, user, loan, cash, _ = loan_client
    await conn.execute("UPDATE accounts SET provider = 'NCBA Bank' WHERE id = $1", cash)
    category = await conn.fetchval("SELECT id FROM categories WHERE user_id = $1 AND name = 'Loan Repayment'", user)
    other_user = await conn.fetchval(
        """INSERT INTO users(email,first_name,last_name,password_hash)
           VALUES($1,'Other','Test','unusable') RETURNING id""", f"other-{uuid4()}@example.com",
    )
    other_cash = await conn.fetchval(
        "INSERT INTO accounts(user_id,account_type,nickname,account_number) VALUES($1,'bank','Test',$2) RETURNING id",
        other_user, str(uuid4()),
    )
    other_loan = await conn.fetchval(
        """INSERT INTO loans_all(user_id,kind,amount,lender_other,linked_account_id)
           VALUES($1,'loan',60000,'Test lender',$2) RETURNING id""", other_user, other_cash,
    )

    description = "AA Loan Repayment 991122"
    first, (payment_id,) = await _parsed_upload(conn, cash, (description, "out", 5000))
    confirm = f"/statement-imports/{first}/confirm"

    def body(loan_id):
        return {"items": [{"transaction_id": str(payment_id), "category_id": str(category), "loan_id": str(loan_id)}]}

    rejection = await client.post(confirm, json=body(other_loan))
    assert rejection.status_code == 422
    assert not await conn.fetchval("SELECT id FROM allocations WHERE transaction_id = $1", payment_id)
    success = await client.post(confirm, json=body(loan))
    assert success.status_code == 200, success.text
    saved = await conn.fetchrow("SELECT loan_id, loan_role FROM allocations WHERE transaction_id = $1", payment_id)
    assert (str(saved["loan_id"]), saved["loan_role"]) == (loan, "repayment")

    await conn.execute(
        """INSERT INTO loans_all(user_id,kind,amount,instalment,lender_other,linked_account_id)
           VALUES($1,'loan',60000,5000,'Test lender',$2)""", user, cash,
    )
    second, _ = await _parsed_upload(conn, cash, (description, "out", 4900))
    preview = await client.get(f"/statement-imports/{second}/preview")
    assert preview.status_code == 200, preview.text
    assert preview.json()["handled"][0]["suggested_loan"] == {
        "loan_id": loan, "loan_name": "Test lender", "loan_role": "repayment",
    }

    await conn.execute("UPDATE loans_all SET status = 'closed' WHERE id = $1::text::uuid", loan)
    closed = await client.get(f"/statement-imports/{second}/preview")
    assert closed.json()["handled"][0]["suggested_loan"] is None
    assert closed.json()["handled"][0]["category_name"] == "Loan Repayment"
    await conn.execute("UPDATE loans_all SET deleted_at = now() WHERE id = $1::text::uuid", loan)
    assert (await client.get(f"/statement-imports/{second}/preview")).json()["handled"][0]["suggested_loan"] is None
    # A hard purge needs to release the allocation's existing role constraint first.
    await conn.execute("DELETE FROM allocations WHERE transaction_id = $1", payment_id)
    await conn.execute("DELETE FROM loans_all WHERE id = $1::text::uuid", loan)
    rule = await conn.fetchrow("SELECT category_id, loan_id FROM user_category_rules WHERE user_id = $1", user)
    assert rule["category_id"] == category and rule["loan_id"] is None


async def test_fuliza_presets_only_link_the_draw_and_repayment_on_accept(loan_client):
    client, conn, user, _, _, _ = loan_client
    cash = await conn.fetchval(
        """INSERT INTO accounts(user_id,account_type,nickname,account_number,provider)
           VALUES($1,'mobile_money','Test M-Pesa',$2,'M-Pesa') RETURNING id""", user, str(uuid4())
    )
    fuliza_id = await conn.fetchval(
        """INSERT INTO loans_all(user_id,kind,amount,lender_other,linked_account_id)
           VALUES($1,'overdraft',6000,'Fuliza',$2) RETURNING id""", user, cash,
    )
    upload, payment_ids = await _parsed_upload(
        conn, cash, ("OverDraft of Credit Party", "in", 100), ("OD Loan Repayment to 991122", "out", 150),
        ("Merchant Payment Fuliza M-Pesa to 991122 - EXAMPLE SHOP", "out", 120),
    )
    preview = await client.get(f"/statement-imports/{upload}/preview")
    assert preview.status_code == 200, preview.text
    rows = {r["transaction_id"]: r for r in preview.json()["handled"]}
    for tid, role in zip(payment_ids[:2], ("payout", "overdraft_repayment")):
        assert rows[str(tid)]["category_name"] is None
        assert rows[str(tid)]["suggested_loan"] == {
            "loan_id": str(fuliza_id), "loan_name": "Fuliza", "loan_role": role,
        }

    list_groups = f"/statement-imports/{upload}/groups?tab=all"
    expected = dict(zip(map(str, payment_ids[:2]), ("overdraft_draw", "overdraft_repayment")))

    async def overdraft_kinds():
        response = await client.get(list_groups)
        assert response.status_code == 200, response.text
        return {r["rows"][0]["transaction_id"]: r["overdraft_kind"]
                for r in response.json()["items"] if r["overdraft_kind"]}

    assert await overdraft_kinds() == expected
    result = await client.post(f"/statement-imports/{upload}/handled/accept", json={})
    assert await overdraft_kinds() == expected
    assert result.status_code == 200, result.text
    saved = await conn.fetch(
        "SELECT loan_id, loan_role, category_id FROM allocations WHERE transaction_id = ANY($1)", payment_ids,
    )
    assert {(r["loan_id"], r["loan_role"], r["category_id"]) for r in saved} == {
        (fuliza_id, "payout", None), (fuliza_id, "overdraft_repayment", None),
    }


async def test_import_suggests_a_single_lender_and_amount_and_remembers_handled_edits(loan_client):
    client, conn, user, loan, cash, _ = loan_client
    await conn.execute("UPDATE accounts SET provider = 'NCBA Bank' WHERE id = $1", cash)
    await conn.execute("UPDATE loans_all SET lender_other = 'NCBA Bank', instalment = 5000 WHERE id = $1::text::uuid", loan)
    description = "AA Loan Repayment 991122"
    first, (payment_id,) = await _parsed_upload(conn, cash, (description, "out", 5000))

    async def suggested_loan(import_id):
        response = await client.get(f"/statement-imports/{import_id}/preview")
        assert response.status_code == 200, response.text
        return response.json()["handled"][0]["suggested_loan"]

    assert (await suggested_loan(first))["loan_id"] == loan
    other = await conn.fetchval(
        """INSERT INTO loans_all(user_id,kind,amount,instalment,lender_other,linked_account_id)
           VALUES($1,'loan',60000,4000,'NCBA Bank',$2) RETURNING id""", user, cash,
    )
    # The other active loan is at the same lender, even though its instalment differs.
    assert await suggested_loan(first) is None
    category = await conn.fetchval("SELECT id FROM categories WHERE user_id = $1 AND name = 'Loan Repayment'", user)
    result = await client.put(f"/transactions/{payment_id}/handling/category", json={
        "category_id": str(category), "loan_id": str(other), "loan_role": "repayment",
    })
    assert result.status_code == 200, result.text
    followup, _ = await _parsed_upload(conn, cash, (description, "out", 4900))
    assert (await suggested_loan(followup))["loan_id"] == str(other)
