from uuid import UUID, uuid4

import pytest

from app.repositories.reports import ReportFilters, _group_by_transaction, fetch_report_rows
from app.services.money_plan_actuals import plan_actuals

from tests.test_loan_allocation_links import loan_client, payment  # noqa: F401


async def plan_entry(conn, user, *, amount=5000, archived=False, days=0, currency="KES", kind="expense",
                     entry_type="general", category=None, loan=None, duration=1):
    plan = await conn.fetchval("""
        INSERT INTO money_plans(user_id,name,period,starts_at,ends_at,status,currency)
        VALUES($1,'Plan A','custom',(current_date+$3::integer)::timestamp AT TIME ZONE 'Africa/Nairobi',
               (current_date+$3::integer+$5::integer)::timestamp AT TIME ZONE 'Africa/Nairobi',$2,$4)
        RETURNING id
    """, user, "archived" if archived else "draft", days, currency, duration)
    return str(await conn.fetchval("""
        INSERT INTO money_plan_entries(plan_id,kind,entry_type,label,amount,category_id,loan_id)
        VALUES($1,$2,$3,'Test entry',$4,$5,$6) RETURNING id
    """, plan, kind, entry_type, amount, category, loan))


async def test_suggestions_scope_owner_dates_currency_and_rank_amount(loan_client):  # noqa: F811
    client, conn, owner, _, cash, _ = loan_client
    transaction = await payment(conn, cash)
    other = await conn.fetchval("""
        INSERT INTO users(email,first_name,last_name,password_hash)
        VALUES($1,'Other','User','unusable') RETURNING id
    """, f"other-{uuid4()}@example.com")
    near = await plan_entry(conn, owner, amount=5100)
    far = await plan_entry(conn, owner, amount=1000, duration=2)
    await plan_entry(conn, owner, archived=True)
    await plan_entry(conn, owner, days=-1)
    await plan_entry(conn, owner, currency="USD", duration=3)
    await plan_entry(conn, owner, kind="income", duration=4)
    await plan_entry(conn, other)
    result = await client.get(f"/transactions/{transaction}/plan-entry-suggestions", params={"kind": "expense"})
    assert result.status_code == 200, result.text
    assert (await client.get(f"/transactions/{transaction}/plan-entry-suggestions")).json() == {
        "has_plan": True, "items": [],
    }
    category = await conn.fetchval(
        "INSERT INTO categories (user_id, name, type) VALUES ($1, 'Exact category', 'expense') RETURNING id",
        owner,
    )
    await conn.execute("UPDATE money_plan_entries SET category_id=$1 WHERE id=$2", category, far)
    filtered = await client.get(f"/transactions/{transaction}/plan-entry-suggestions",
                                params={"kind": "expense", "category_id": str(category)})
    assert [item["id"] for item in filtered.json()["items"]] == [far]
    txn_date = await conn.fetchval("SELECT txn_date FROM transactions WHERE id=$1", transaction)
    draft = await client.get("/transactions/plan-entry-suggestions/draft", params={
        "account_id": str(cash), "txn_date": txn_date.isoformat(), "direction": "out",
        "kind": "expense", "category_id": str(category), "amount": "5000",
    })
    assert draft.status_code == 200, draft.text
    assert [item["id"] for item in draft.json()["items"]] == [far]
    items = result.json()["items"]
    assert [item["id"] for item in items if item["entry_type"] != "plan"] == [near, far]
    assert items[0]["plan_name"] == "Plan A"
    incoming = await client.get(f"/transactions/{transaction}/plan-entry-suggestions", params={"kind": "income"})
    assert all(item["entry_type"] == "plan" for item in incoming.json()["items"])
    assert (await client.get(f"/transactions/{uuid4()}/plan-entry-suggestions",
                             params={"kind": "expense"})).status_code == 404


async def test_split_create_update_and_delete_entry_link(loan_client):  # noqa: F811
    client, conn, owner, _, cash, _ = loan_client
    transaction = await payment(conn, cash)
    entry = await plan_entry(conn, owner)
    path = f"/transactions/{transaction}/allocations"
    posted = await client.post(path, json={"allocations": [{"amount": 1000, "money_plan_entry_id": entry}]})
    assert posted.status_code == 201, posted.text
    row, = posted.json()["allocations"]
    assert row["money_plan_entry_id"] == entry
    item = f"{path}/{row['id']}"
    kept = await client.patch(item, json={"note": "Keep the link"})
    assert kept.json()["allocations"][0]["money_plan_entry_id"] == entry
    cleared = await client.patch(item, json={"money_plan_entry_id": None})
    assert cleared.json()["allocations"][0]["money_plan_entry_id"] is None
    changed = await client.patch(item, json={"money_plan_entry_id": entry})
    assert changed.json()["allocations"][0]["money_plan_entry_id"] == entry
    await conn.execute("DELETE FROM money_plan_entries WHERE id=$1", entry)
    read = await client.get(f"/transactions/{transaction}")
    assert read.json()["allocations"][0]["money_plan_entry_id"] is None


@pytest.mark.parametrize("changes", [{"days": -1}, {"currency": "USD"}, {"archived": True}, {"kind": "income"}])
async def test_invalid_plan_entry_rejects_allocation(loan_client, changes):  # noqa: F811
    client, conn, owner, _, cash, _ = loan_client
    transaction = await payment(conn, cash)
    entry = await plan_entry(conn, owner, **changes)
    result = await client.post(f"/transactions/{transaction}/allocations", json={
        "allocations": [{"amount": 1000, "money_plan_entry_id": entry}],
    })
    assert result.status_code == 422, result.text
    assert not await conn.fetchval("SELECT EXISTS(SELECT FROM allocations WHERE transaction_id=$1)", transaction)


async def test_whole_row_replacement_and_statement_apply_link(loan_client):  # noqa: F811
    client, conn, owner, loan, cash, _ = loan_client
    first = await payment(conn, cash)
    second = await payment(conn, cash)
    entry = await plan_entry(conn, owner, entry_type="loan_repayment", loan=loan)
    choice = {"kind": "loan_repayment", "loan_id": loan, "loan_role": "repayment", "money_plan_entry_id": entry}
    saved = await client.post("/category-applies", json={"groups": [{**choice, "transaction_ids": [first, second]}]})
    assert saved.status_code == 201, saved.text
    assert saved.json()["groups"][0]["money_plan_entry_id"] == entry
    changed = await client.put(f"/transactions/{first}/allocation", json={**choice, "money_plan_entry_id": None})
    assert changed.status_code == 200, changed.text
    assert changed.json()["allocations"][0]["money_plan_entry_id"] is None
    read = await client.get(f"/transactions/{second}")
    assert read.json()["allocations"][0]["money_plan_entry_id"] == entry


async def test_saving_and_foreign_entry(loan_client):  # noqa: F811
    client, conn, owner, _, cash, _ = loan_client
    debit = await payment(conn, cash)
    savings = await plan_entry(conn, owner, entry_type="saving")
    other = await conn.fetchval("""
        INSERT INTO users(email,first_name,last_name,password_hash)
        VALUES($1,'Other','User','unusable') RETURNING id
    """, f"other-{uuid4()}@example.com")
    foreign_savings = await plan_entry(conn, other, entry_type="saving")
    path = f"/transactions/{debit}/allocation"
    rejected = await client.put(path, json={"kind": "saving", "money_plan_entry_id": foreign_savings})
    assert rejected.status_code == 422, rejected.text
    saved = await client.put(path, json={"kind": "saving", "money_plan_entry_id": savings})
    assert saved.status_code == 200, saved.text
    assert saved.json()["allocations"][0]["money_plan_entry_id"] == savings


async def test_handled_category_accepts_and_keeps_a_link(loan_client):  # noqa: F811
    client, conn, owner, _, cash, _ = loan_client
    transaction = await payment(conn, cash)
    await conn.execute("UPDATE transactions SET handled_as='charge', handled_reason='Test imported charge' WHERE id=$1", transaction)
    category = str(await conn.fetchval("SELECT id FROM categories WHERE user_id=$1 AND type='expense' AND entry_type='general' LIMIT 1", owner))
    entry = await plan_entry(conn, owner)
    path = f"/transactions/{transaction}/handling/category"
    saved = await client.put(path, json={"category_id": category, "money_plan_entry_id": entry})
    assert saved.status_code == 200, saved.text
    assert saved.json()["money_plan_entry_id"] == entry
    kept = await client.put(path, json={"category_id": category})
    assert kept.json()["money_plan_entry_id"] == entry
    cleared = await client.put(path, json={"category_id": category, "money_plan_entry_id": None})
    assert cleared.json()["money_plan_entry_id"] is None


async def test_no_allocation_can_link_to_an_open_plan(loan_client):  # noqa: F811
    client, conn, owner, _, cash, _ = loan_client
    transaction = await payment(conn, cash)
    entry_id = await plan_entry(conn, owner)
    plan_id = str(await conn.fetchval("SELECT plan_id FROM money_plan_entries WHERE id=$1", entry_id))
    await conn.execute("DELETE FROM money_plan_entries WHERE id=$1", entry_id)
    route = f"/transactions/{transaction}"
    result = await client.get(route + "/plan-entry-suggestions", params={"kind": "none"})
    assert [(item["id"], item["entry_type"]) for item in result.json()["items"]] == [(plan_id, "plan")]

    saved = await client.put(route + "/allocation", json={"kind": "none", "money_plan_id": plan_id})
    assert saved.status_code == 200, saved.text
    allocation = saved.json()["allocations"][0]
    assert allocation["money_plan_id"] == plan_id and allocation["money_plan_entry_id"] is None
    assert allocation["category_id"] is None

    rows = await fetch_report_rows(conn, ReportFilters(user_id=owner, currency="KES", account_id=cash))
    actual, entries = plan_actuals(_group_by_transaction(rows), [], plan_id=UUID(plan_id))
    assert float(actual["spending"]) == float(allocation["original_amount"])
    assert not entries
    other, _ = plan_actuals(_group_by_transaction(rows), [], plan_id=uuid4())
    assert not other["spending"]
    response = await client.patch(route + "/allocations/" + allocation["id"], json={"money_plan_id": None})
    assert response.status_code == 200, response.text
    assert response.json()["allocations"][0]["money_plan_id"] is None

    category = await conn.fetchval(
        "INSERT INTO categories (user_id, name, type) VALUES ($1, 'Open plan filter', 'expense') RETURNING id",
        owner,
    )
    filtered = await client.get(route + "/plan-entry-suggestions", params={"kind": "expense", "category_id": str(category)})
    assert filtered.json()["items"] == []
    rejected = await client.put(route + "/allocation", json={"category_id": str(category), "money_plan_id": plan_id})
    assert rejected.status_code == 422

    relinked = await client.put(route + "/allocation", json={"kind": "none", "money_plan_id": plan_id})
    assert relinked.status_code == 200, relinked.text
    assert (await client.delete(f"/money-plans/{plan_id}")).status_code == 204
    retained = await client.get(route)
    assert retained.status_code == 200, retained.text
    assert retained.json()["allocations"][0]["money_plan_id"] is None


async def test_upload_plan_links_choose_the_shortest_matching_window_per_row(loan_client):
    client, conn, owner, _, cash, _ = loan_client
    category = await conn.fetchval(
        "INSERT INTO categories (user_id, name, type) VALUES ($1, 'Fuel for upload', 'expense') RETURNING id",
        owner,
    )
    wide = await plan_entry(conn, owner, amount=5000, category=category, duration=7)
    narrow = await plan_entry(conn, owner, amount=100, category=category, duration=2)
    import_id = await conn.fetchval("""
        INSERT INTO statement_imports(account_id,file_name,storage_key,status)
        VALUES ($1,'Fuel statement','fuel-statement','parsed') RETURNING id
    """, cash)
    first, second = [await payment(conn, cash) for _ in range(2)]
    await conn.execute("UPDATE transactions SET import_id=$1 WHERE id=ANY($2::uuid[])", import_id, [first, second])
    await conn.execute("UPDATE transactions SET txn_date=current_date+3 WHERE id=$1", second)

    applied = await client.post("/category-applies", json={
        "import_id": str(import_id),
        "groups": [{"transaction_ids": [first, second], "category_id": str(category)}],
    })
    assert applied.status_code == 201, applied.text
    review = await client.get(f"/statement-imports/{import_id}/review")
    assert review.status_code == 200, review.text
    lines = {row["transaction_id"]: row for group in review.json()["items"] for row in group["rows"]}
    assert lines[first]["money_plan_entry_id"] == narrow
    assert lines[second]["money_plan_entry_id"] == wide
    path = f"/transactions/{first}/allocations/{lines[first]['plan_allocations'][0]['id']}"
    changed = await client.patch(path, json={"money_plan_entry_id": wide})
    assert changed.status_code == 200, changed.text
    cleared = await client.patch(path, json={"money_plan_entry_id": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["allocations"][0]["money_plan_entry_id"] is None
