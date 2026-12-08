"""Cash-report regressions on a migrated LOANS_TEST_DATABASE_URL."""
import csv
import io
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from app.repositories.budget_plans import list_budget_plans, list_plan_money_flows, plan_totals
import test_loan_allocation_links

loan_client = test_loan_allocation_links.loan_client


async def test_debt_and_cash_sides_and_split_allocations(loan_client):
    client, conn, user, loan, cash, ledger = loan_client
    today = await conn.fetchval("SELECT CURRENT_DATE")
    overdraft_ledger = await conn.fetchval(
        """INSERT INTO accounts(user_id,account_type,nickname,account_number)
           VALUES($1,'overdraft','Overdraft',$2) RETURNING id""", user, str(uuid4()))
    overdraft = await conn.fetchval(
        """INSERT INTO loans_all(user_id,kind,amount,lender_other,ledger_account_id)
           VALUES($1,'overdraft',10000,'Overdraft',$2) RETURNING id""", user, overdraft_ledger)
    loan_sub_ledger = await conn.fetchval(
        """INSERT INTO sub_ledgers(account_id,name,balance_treatment,role)
           VALUES($1,'Instant Loan','deduction','loan') RETURNING id""", cash)
    categories = {r["name"]: r["id"] for r in await conn.fetch(
        "SELECT id, name FROM categories WHERE user_id=$1", user)}

    async def txn(account, name, amount, direction="out", sub_ledger=None):
        return await conn.fetchval(
            """INSERT INTO transactions(account_id,description,amount,direction,currency,txn_date,sub_ledger_id)
               VALUES($1,$2,$3,$4,'KES',CURRENT_DATE,$5) RETURNING id""", account, name, amount, direction, sub_ledger)

    async def allocate(tid, amount, category=None, loan_id=None, role=None):
        category_id = categories[category] if category else None
        await conn.execute(
            """INSERT INTO allocations(transaction_id,category_id,loan_id,loan_role,original_amount,
                                        original_currency,amount,currency)
               VALUES($1,$2,$3,$4,$5,'KES',$5,'KES')""", tid, category_id, loan_id, role, amount)

    # A loan statement mirrors the real cash repayment. A legacy categorized
    # mirror must stay out of budgets and category reports too.
    await allocate(await txn(cash, "Bank repayment", 1200), 1200, "Loan Repayment", loan, "repayment")
    await allocate(await txn(ledger, "Lender mirror", 1200, "in"), 1200, "Loan Repayment")
    await allocate(await txn(cash, "SACCO loan mirror", 250, sub_ledger=loan_sub_ledger), 250, "Groceries")
    await txn(overdraft_ledger, "Overdraft ledger only", 900)
    await allocate(await txn(cash, "Funded groceries", 300), 300, "Groceries")
    await allocate(await txn(cash, "Overdraft fee", 25), 25, "Overdraft charges", overdraft, "charge")
    repayment = await txn(cash, "Overdraft repayment", 500)
    filed = await client.post("/category-applies", json={"groups": [{
        "transaction_ids": [str(repayment)], "kind": "loan_repayment", "loan_role": "overdraft_repayment",
        "loan_id": str(overdraft), "per_line": True,
    }]})
    assert filed.status_code == 201, filed.text
    group, = filed.json()["groups"]
    assert (group["kind"], group["loan_role"], group["category_id"]) == ("loan_repayment", "overdraft_repayment", None)
    assert await conn.fetchval("SELECT kind FROM category_applies WHERE id=$1", group["apply_id"]) == "loan_repayment"

    split = await txn(cash, "Split debit", 200)
    await allocate(split, 110, loan_id=overdraft, role="overdraft_repayment")
    await allocate(split, 60, "Groceries")  # 30 still unreconciled
    split = await txn(cash, "Split credit", 1000, "in")
    await allocate(split, 700, role="payout")
    await allocate(split, 200, "Salary")  # 100 still unreconciled
    await allocate(await txn(cash, "Loan payout", 500, "in"), 500, role="payout")

    async def get(url, params=None):
        response = await client.get(url, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    report = await get("/reports", {"currency": "KES"})
    assert (Decimal(report["total_in"]), Decimal(report["total_out"])) == (300, 1615)
    assert Decimal(report["unreconciled_total"]) == 130
    assert Decimal(report["reconciled_no_category_total"]) == 0
    assert {c["category_name"]: Decimal(c["total"]) for c in report["by_category"]} == {
        "Groceries": 360, "Overdraft charges": 25, "Loan Repayment": 1200, "Salary": 200}

    filtered = await get("/reports", {"currency": "KES", "account_id": str(ledger)})
    assert Decimal(filtered["total_in"]) == 0 and not filtered["by_category"]
    dashboard = await get("/dashboard", {"from": str(today), "to": str(today), "currency": "KES"})
    assert (Decimal(dashboard["total_in"]), Decimal(dashboard["total_out"])) == (300, 1615)
    assert [r["account_id"] for r in dashboard["accounts"]] == [str(cash)]
    summary, = (await get("/reports/accounts"))["items"]
    assert (summary["account_id"], Decimal(summary["money_in"]), Decimal(summary["money_out"])) == (str(cash), 200, 1585)
    same_day, = (await get("/reports/accounts", {"from": str(today), "to": str(today)}))["items"]
    assert same_day == summary
    yesterday = str(today - timedelta(days=1))
    out_of_range, = (await get("/reports/accounts", {"from": yesterday, "to": yesterday}))["items"]
    assert out_of_range["account_id"] == str(cash)
    assert Decimal(out_of_range["money_in"]) == Decimal(out_of_range["money_out"]) == 0
    assert await plan_totals(conn, user_id=user, currency="KES", starts_at=today, ends_at=today) == (200, 1585, 0)

    plan = await conn.fetchval(
        """INSERT INTO budget_plans(user_id,period,starts_at,ends_at)
           VALUES($1,'daily',CURRENT_DATE,CURRENT_DATE + 1) RETURNING id""", user)
    await conn.execute("INSERT INTO budgets(plan_id,category_id,limit_amount) VALUES($1,$2,500)",
                       plan, categories["Groceries"])
    flows = await list_plan_money_flows(conn, plan_id=plan, user_id=user)
    assert {r["description"] for r in flows["money_out"]} == {
        "Bank repayment", "Funded groceries", "Overdraft fee", "Split debit"}
    listed, = await list_budget_plans(conn, user_id=user)
    assert listed["budgets"][0]["consumed"] == 360

    exported = await client.get("/reports/export.csv", params={"currency": "KES"})
    assert exported.status_code == 200, exported.text
    rows = list(csv.reader(io.StringIO(exported.text)))
    headers = [h.lower() for h in rows[0]]
    exported_amounts = {r[headers.index("description")]: Decimal(r[headers.index("amount")]) for r in rows[1:]}
    assert exported_amounts == {
        "Bank repayment": 1200, "Funded groceries": 300, "Overdraft fee": 25, "Split debit": 90, "Split credit": 300}


async def test_legacy_mpesa_statements_exclude_only_debt_lines(loan_client):
    client, conn, _, _, cash, _ = loan_client
    await conn.execute("UPDATE accounts SET account_type='mobile_money',provider='M-Pesa' WHERE id=$1", cash)
    for source, description, direction, amount, dismissed in [
        ("statement", "OverDraft of Credit Party", "in", 80, False),
        ("statement", "OD Loan Repayment to Fuliza", "out", 80, False),
        ("statement", "Merchant Payment Fuliza M-Pesa", "out", 120, False),
        ("statement", "FULIZA ACCESS FEE", "out", 5, False),
        ("statement", "OD Loan Repayment", "out", 10, True),
        ("manual", "OD Loan Repayment", "out", 20, False),
    ]:
        await conn.execute(
            """INSERT INTO transactions(account_id,source,description,direction,amount,handling_dismissed,currency,txn_date)
               VALUES($1,$2,$3,$4,$5,$6,'KES',CURRENT_DATE)""", cash, source, description, direction, amount, dismissed)

    today = str(await conn.fetchval("SELECT CURRENT_DATE"))
    for url in ("/reports", "/dashboard"):
        response = await client.get(url, params={"currency": "KES", "from": today, "to": today})
        assert response.status_code == 200, response.text
        assert (Decimal(response.json()["total_in"]), Decimal(response.json()["total_out"])) == (0, 155)
    statement = await client.get("/reports/transaction-statement", params={"account_id": str(cash)})
    assert statement.status_code == 200, statement.text
    assert (Decimal(statement.json()["total_credit"]), Decimal(statement.json()["total_debit"])) == (80, 235)


async def test_explicit_split_on_previously_handled_cash_credit(loan_client):
    client, conn, _, _, cash, _ = loan_client
    txn = await conn.fetchval(
        """INSERT INTO transactions(account_id,amount,direction,currency,txn_date,handled_as,handled_reason)
           VALUES($1,1000,'in','KES',CURRENT_DATE,'loan','Imported payout') RETURNING id""", cash)
    await conn.execute(
        """INSERT INTO allocations(transaction_id,original_amount,original_currency,amount,currency,loan_role)
           VALUES($1,400,'KES',400,'KES','payout'),($1,300,'KES',300,'KES',NULL)""", txn)
    today = str(await conn.fetchval("SELECT CURRENT_DATE"))
    for url in ("/reports", "/dashboard"):
        response = await client.get(url, params={"currency": "KES", "from": today, "to": today})
        assert response.status_code == 200, response.text
        assert Decimal(response.json()["total_in"]) == 600
    summary, = (await client.get("/reports/accounts")).json()["items"]
    assert Decimal(summary["money_in"]) == 300


async def test_new_repayment_posts_cash_and_loan_together(loan_client):
    client, conn, _, loan, cash, _ = loan_client
    today = await conn.fetchval("SELECT CURRENT_DATE")
    body = {"repayment_for_loan_id": loan, "transactions": [{
        "direction": "out", "account_id": str(cash), "txn_date": str(today), "amount": 375,
        "description": "Manual instalment", "client_id": str(uuid4()),
    }]}
    saved = await client.post("/transactions/batch", json=body)
    assert saved.status_code == 201, saved.text
    assert saved.json()["items"][0]["status"] == "reconciled"
    allocation = await conn.fetchrow("SELECT loan_id, loan_role, amount FROM allocations WHERE transaction_id=$1",
                                     saved.json()["items"][0]["id"])
    assert (str(allocation["loan_id"]), allocation["loan_role"], allocation["amount"]) == (loan, "repayment", 375)
    repeat = await client.post("/transactions/batch", json=body)
    assert repeat.status_code == 409
    rejected = await client.post("/transactions/batch", json={**body, "repayment_for_loan_id": str(uuid4()),
        "transactions": [{**body["transactions"][0], "client_id": str(uuid4())}]})
    assert rejected.status_code == 422
    assert await conn.fetchval("SELECT COUNT(*) FROM transactions WHERE account_id=$1", cash) == 1
