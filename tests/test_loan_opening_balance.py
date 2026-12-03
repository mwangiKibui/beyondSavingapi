"""Run against a migrated PostgreSQL database by setting LOANS_TEST_DATABASE_URL."""
import os
from datetime import timedelta
from uuid import uuid4

import asyncpg
import pytest

from app.repositories.loan_activity import get_loan_activity
from app.repositories.loans import list_loans


@pytest.fixture
async def loan_db():
    dsn = os.environ.get("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("LOANS_TEST_DATABASE_URL is required for the PostgreSQL loan balance test")
    conn = await asyncpg.connect(dsn)
    tx = conn.transaction()
    await tx.start()
    try:
        yield conn
    finally:
        await tx.rollback()
        await conn.close()


async def test_opening_balance_is_end_of_day_and_later_statement_wins(loan_db):
    conn = loan_db
    user = await conn.fetchval(
        """INSERT INTO users (email, first_name, last_name, password_hash)
           VALUES ($1, 'Loan', 'Test', 'unusable') RETURNING id""", f"loan-test-{uuid4()}@example.com",
    )
    cash, ledger = [
        await conn.fetchval(
            """INSERT INTO accounts (user_id, account_type, nickname, account_number)
               VALUES ($1, $2, 'Test', $3) RETURNING id""", user, kind, str(uuid4()),
        )
        for kind in ("bank", "loan")
    ]
    opening_day = await conn.fetchval("SELECT CURRENT_DATE - 10")
    loan = await conn.fetchval(
        """INSERT INTO loans_all (user_id, kind, tracking_mode, opening_balance, opening_balance_date,
                                  lender_other, ledger_account_id)
           VALUES ($1, 'loan', 'existing', 1000, $2, 'Test lender', $3) RETURNING id""", user, opening_day, ledger,
    )

    async def balance(expected_progress=None):
        item, = await list_loans(conn, user_id=user, kind="loan", status="active")
        assert item["amount"] is None and item["percent_paid_off"] == expected_progress
        return item["balance"]

    async def statement(days, balance_after):
        await conn.execute(
            """INSERT INTO transactions (account_id, source, txn_date, amount, direction, currency, balance_after)
               VALUES ($1, 'statement', $2, 10, 'out', 'KES', $3)""",
            ledger, opening_day + timedelta(days=days), balance_after,
        )

    async def repay(days, amount):
        txn = await conn.fetchval(
            """INSERT INTO transactions (account_id, txn_date, amount, direction, currency)
               VALUES ($1, $2, $3, 'out', 'KES') RETURNING id""", cash, opening_day + timedelta(days=days), amount,
        )
        await conn.execute(
            """INSERT INTO allocations (transaction_id, loan_id, loan_role, original_currency, original_amount, currency, amount)
               VALUES ($1, $2, 'repayment', 'KES', $3, 'KES', $3)""", txn, loan, amount,
        )

    await statement(-3, 1200)
    await statement(0, 1100)
    await repay(-1, 50)
    await repay(0, 60)
    assert await balance() == 1000
    await repay(1, 100)
    assert await balance() == 900
    await statement(2, 850)
    await repay(2, 50)  # This cash row mirrors a payment included in the lender's closing balance.
    assert await balance() == 850
    await repay(3, 150)
    assert await balance() == 700

    await conn.execute("UPDATE loans_all SET total_to_repay = 2000 WHERE id = $1", loan)
    assert await balance(expected_progress=65) == 700


async def test_new_loan_uses_contractual_total_until_replaced_by_verified_balance(loan_db):
    conn = loan_db
    user = await conn.fetchval(
        """INSERT INTO users (email, first_name, last_name, password_hash)
           VALUES ($1, 'Loan', 'Test', 'unusable') RETURNING id""", f"loan-test-{uuid4()}@example.com",
    )
    ledger = await conn.fetchval(
        """INSERT INTO accounts (user_id, account_type, nickname, account_number)
           VALUES ($1, 'loan', 'Test', $2) RETURNING id""", user, str(uuid4()),
    )
    loan = await conn.fetchval(
        """INSERT INTO loans_all (user_id, kind, amount, total_to_repay, lender_other, ledger_account_id)
           VALUES ($1, 'loan', 10000, 12000, 'Lender', $2) RETURNING id""", user, ledger,
    )

    async def read_balance():
        item, = await list_loans(conn, user_id=user, kind="loan", status="active")
        assert item["amount"] == 10000 and item["total_to_repay"] == 12000
        return item["balance"], item["percent_paid_off"]

    assert await read_balance() == (12000, 0)
    txn = await conn.fetchval(
        """INSERT INTO transactions (account_id, txn_date, amount, direction, currency)
           VALUES ($1, CURRENT_DATE-2, 3000, 'out', 'KES') RETURNING id""", ledger,
    )
    await conn.execute(
        """INSERT INTO allocations (transaction_id, loan_id, loan_role, original_currency, original_amount, currency, amount)
           VALUES ($1, $2, 'repayment', 'KES', 3000, 'KES', 3000)""", txn, loan,
    )
    assert await read_balance() == (9000, 25)
    await conn.execute(
        """INSERT INTO transactions (account_id, source, txn_date, amount, direction, currency, balance_after)
           VALUES ($1, 'statement', CURRENT_DATE-1, 600, 'out', 'KES', 8400)""", ledger,
    )
    assert await read_balance() == (8400, 30)


async def test_activity_mirrored_loan_recovery_counts_once_and_reports_only_identified_interest(loan_db):
    conn = loan_db

    async def account():
        user = await conn.fetchval(
            """INSERT INTO users (email, first_name, last_name, password_hash)
               VALUES ($1, 'Loan', 'Test', 'unusable') RETURNING id""", f"loan-history-{uuid4()}@example.com",
        )
        acc = await conn.fetchval(
            """INSERT INTO accounts (user_id, account_type, nickname, account_number, provider)
               VALUES ($1, 'sacco', 'Test', $2, 'Mentor Sacco') RETURNING id""", user, str(uuid4()),
        )
        return user, acc

    owner, sacco = await account()
    other, foreign_account = await account()
    sub = await conn.fetchval(
        """INSERT INTO sub_ledgers (account_id, name, role, balance_treatment)
           VALUES ($1, 'Loan', 'loan', 'deduction') RETURNING id""", sacco,
    )
    loan = await conn.fetchval(
        """INSERT INTO loans_all (user_id, kind, lender_other, linked_account_id, linked_sub_ledger_id,
                                  amount, total_to_repay, ends_on)
           VALUES ($1, 'loan', 'Mentor Sacco', $2, $3, 10000, 12000, CURRENT_DATE + 50) RETURNING id""",
        owner, sacco, sub,
    )

    async def txn(desc, amount, *, account_id=sacco, section=None, days=2, currency="KES", transfer=None):
        return await conn.fetchval(
            """INSERT INTO transactions (account_id, sub_ledger_id, source, txn_date, amount, currency, direction,
                                         description, transfer_group_id)
               VALUES ($1, $2, 'statement', CURRENT_DATE - $3::integer, $4, $5, 'out', $6, $7) RETURNING id""",
            account_id, section, days, amount, currency, desc, transfer,
        )

    async def allocate(transaction, amount, role="repayment"):
        await conn.execute(
            """INSERT INTO allocations (transaction_id, loan_id, loan_role, amount, currency, original_amount, original_currency)
               VALUES ($1, $2, $3, $4, 'KES', $4, 'KES')""", transaction, loan, role, amount,
        )

    async def read(limit=20, offset=0):
        return await get_loan_activity(conn, user_id=owner, loan_id=loan, limit=limit, offset=offset)

    initial = await read()
    assert initial["total"] == 0 and initial["items"] == [] and initial["interest_paid"] is None
    assert initial["projected_end_date"] == await conn.fetchval("SELECT CURRENT_DATE + 50")
    assert await get_loan_activity(conn, user_id=other, loan_id=loan, limit=20, offset=0) is None

    # One cash recovery, split into principal and interest on the same loan ledger.
    cash = await txn("ATRC-009 Loan Recovery:-Instant Loan", 500)
    await allocate(cash, 300)
    await allocate(cash, 200)
    await txn("ATRC-009 Loan Recovery(Int. Paid -Instant Loan)", 40, section=sub)
    await txn("ATRC-009 Loan Recovery(Prn. Paid -Instant Loan)", 460, section=sub)
    unmatched = await txn("Partial reimbursement", 500, section=sub, days=2)
    # An accrued charge is real activity but does not count as interest paid.
    charge = await txn("Interest Due-102026", 60, section=sub, days=1)
    await allocate(charge, 60, "charge")
    # An externally paired lender and cash posting have an explicit matching group.
    pair = uuid4()
    paired = await txn("Payment", 500, transfer=pair)
    await allocate(paired, 500)
    await txn("Credit from bank", 500, section=sub, transfer=pair)
    # Unlinked/future/foreign rows cannot supply activity for this loan.
    await txn("ATRC-010 Loan Recovery(Int. Paid -Instant Loan)", 600)
    await txn("ATRC-011 Loan Recovery(Int. Paid -Instant Loan)", 700, section=sub, currency="USD")
    await txn("ATRC-012 Loan Recovery(Int. Paid -Instant Loan)", 800, section=sub, days=-1)
    await allocate(await txn("Other account", 999, account_id=foreign_account), 999)
    deleted = await txn("Deleted payment", 900, section=sub)
    await conn.execute("UPDATE transactions_all SET deleted_at = now() WHERE id = $1", deleted)

    detail = await read()
    assert detail["total"] == 4 and detail["interest_paid"] == 40
    assert {(i["transaction_id"], i["kind"], i["amount"]) for i in detail["items"]} == {
        (cash, "repayment", 500), (paired, "repayment", 500), (charge, "charge", 60), (unmatched, "statement", 500),
    }
    first_page = await read(limit=1)
    assert first_page["items"][0]["transaction_id"] == charge
    assert first_page["total"] == 4 and first_page["interest_paid"] == 40
    assert (await read(limit=1, offset=4))["items"] == []
