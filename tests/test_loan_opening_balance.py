"""Run against a migrated PostgreSQL database by setting LOANS_TEST_DATABASE_URL."""
import os
from datetime import timedelta
from uuid import uuid4

import asyncpg
import pytest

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

    async def balance():
        item, = await list_loans(conn, user_id=user, kind="loan", status="active")
        assert item["amount"] is None and item["percent_paid_off"] is None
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
