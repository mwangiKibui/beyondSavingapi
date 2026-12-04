"""Run against a migrated PostgreSQL database by setting LOANS_TEST_DATABASE_URL."""
import json
import os
from pathlib import Path
from datetime import timedelta
from uuid import uuid4

import asyncpg
import pytest

from app.parsers.base import derive_opening_balance
from app.parsers.profiles.reader import read_transactions
from app.parsers.profiles.schema import validate_profile
from app.repositories.transactions import insert_transactions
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


async def test_fuliza_overdraft_uses_only_its_own_statement_movements(loan_db):
    conn = loan_db
    today = await conn.fetchval("SELECT CURRENT_DATE")
    previous_month = today.replace(day=1) - timedelta(days=1)
    previous_year = today.replace(month=1, day=1) - timedelta(days=1)
    owner = await conn.fetchval(
        "INSERT INTO users (email, first_name, last_name, password_hash) VALUES ($1, 'A', 'B', 'x') RETURNING id",
        f"fuliza-{uuid4()}@example.com",
    )

    async def account(provider, kind):
        return await conn.fetchval(
            """INSERT INTO accounts (user_id, account_type, provider, nickname, account_number)
               VALUES ($1, $2, $3, 'My account', $4) RETURNING id""", owner, kind, provider, str(uuid4()),
        )

    mobile = await account("M-Pesa", "mobile_money")
    bank = await account("Equity Bank", "bank")

    async def facility(account_id, lender):
        return await conn.fetchval(
            """INSERT INTO loans_all (user_id, kind, lender_other, linked_account_id, amount,
                                  tracking_mode, opening_balance, opening_balance_date)
               VALUES ($1, 'overdraft', $2, $3, 5000, 'existing', 100, $4) RETURNING id""",
            owner, lender, account_id, today - timedelta(days=1),
        )

    fuliza = await facility(mobile, "Fuliza")
    bank_od = await facility(bank, "Equity Bank")

    async def row(description, direction, amount, *, day=today, acct=mobile, currency="KES", source="statement"):
        return await conn.fetchval(
            """INSERT INTO transactions (account_id, txn_date, source, direction, currency, amount, description)
               VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id""",
            acct, day, source, direction, currency, amount, description,
        )

    async def link(txn, amount, loan, role):
        await conn.execute(
            """INSERT INTO allocations (transaction_id, loan_id, loan_role, amount, currency, original_amount, original_currency)
               VALUES ($1, $2, $3, $4, 'KES', $4, 'KES')""", txn, loan, role, amount,
        )

    draw = await row("OverDraft of Credit Party", "in", 450)
    repayment = await row("OD Loan Repayment to 000000", "out", 125)
    await link(repayment, 125, fuliza, "overdraft_repayment")  # Explicit link wins over detection.
    charge = await row("Fuliza M-Pesa Maintenance Fee", "out", 6)
    old_charge = await row("OD Loan Charge", "out", 7, day=previous_month)
    older_charge = await row("Fuliza Access Fee", "out", 8, day=previous_year)
    old_draw = await row("OverDraft of Credit Party", "in", 240, day=today - timedelta(days=1))
    # These values must never be counted against Fuliza.
    await row("Pay Bill Fuliza M-Pesa to 12345", "out", 600)
    await row("Customer Transfer of Funds Charge", "out", 13)
    await row("OD Loan Repayment", "in", 90)
    await row("OverDraft of Credit Party", "in", 90, acct=bank)
    await row("OverDraft of Credit Party", "in", 90, currency="USD")
    await row("OverDraft of Credit Party", "in", 90, source="manual")
    await row("OverDraft of Credit Party", "in", 90, day=today + timedelta(days=1))
    overridden = await row("OverDraft of Credit Party", "in", 25)
    await link(overridden, 25, bank_od, "payout")
    bank_fee = await row("Facility fee", "out", 23, acct=bank)
    await link(bank_fee, 23, bank_od, "charge")

    async def summaries():
        return {i["id"]: i for i in await list_loans(conn, user_id=owner, kind="overdraft", status=None)}

    items = await summaries()
    item = items[fuliza]
    assert (item["amount"], item["balance"], item["linked_account_name"]) == (5000, 425, "My account")
    assert item["charges_month"] == 6
    assert item["charges_year"] == (13 if previous_month.year == today.year else 6)
    assert item["repaid_month"] == 125
    assert item["drawn_month"] == 450 + (240 if today.day > 1 else 0)
    assert items[bank_od]["balance"] == 125 and items[bank_od]["charges_month"] == 23

    async def read(offset=0, limit=20):
        return await get_loan_activity(conn, user_id=owner, loan_id=fuliza, limit=limit, offset=offset)

    expected = {draw, repayment, charge, old_charge, older_charge, old_draw}
    items = await read()
    assert items["total"] == len(expected)
    assert {i["transaction_id"] for i in items["items"]} == expected
    assert (await read(offset=2, limit=2))["items"] == items["items"][2:4]
    # Two facilities claiming the same statement are ambiguous; only explicit links survive.
    successor = await facility(mobile, "Fuliza MPesa")
    assert (await read())["total"] == 1
    assert (await summaries())[fuliza]["balance"] == 0
    # A replacement can read rows after its opening when the prior facility is closed.
    # Explicit links remain with that prior facility even when dated after the switch.
    await conn.execute("UPDATE loans_all SET status = 'closed' WHERE id = $1", fuliza)
    replacement = await get_loan_activity(conn, user_id=owner, loan_id=successor, limit=20, offset=0)
    assert {i["transaction_id"] for i in replacement["items"]} == {draw, charge}
    assert (await read())["items"][0]["transaction_id"] == repayment
    latest = (await summaries())[successor]
    assert (latest["balance"], latest["charges_month"]) == (550, 6)


async def test_lender_columns_survive_import_and_reconcile_same_day_payments(loan_db):
    conn = loan_db
    sample = Path(__file__).parent / "fixtures/statements/sample_lender"
    profile = validate_profile(json.loads((sample / "profile.json").read_text()))
    rows = read_transactions((sample / "loan.csv").read_bytes(), profile, default_currency="KES")
    today = await conn.fetchval("SELECT CURRENT_DATE")
    for i, row in enumerate(rows):
        row["txn_date"] = today - timedelta(days=2 if i == 0 else 1)
    owner = await conn.fetchval("""
        INSERT INTO users(email, first_name, last_name, password_hash)
        VALUES ($1, 'Reader', 'Test', 'unusable') RETURNING id""", f"ledger-{uuid4()}@example.com")
    ledger = await conn.fetchval("""
        INSERT INTO accounts(user_id, account_type, nickname, account_number)
        VALUES ($1, 'loan', 'Test debt', $2) RETURNING id""", owner, str(uuid4()))
    loan = await conn.fetchval("""
        INSERT INTO loans_all(user_id, kind, tracking_mode, amount, lender_other, ledger_account_id)
        VALUES ($1, 'loan', 'new', 10000, 'Test lender', $2) RETURNING id""", owner, ledger)
    opening, day = derive_opening_balance(rows)
    upload = await conn.fetchval("""
        INSERT INTO statement_imports(account_id, file_name, storage_key, opening_balance, opening_balance_date)
        VALUES ($1, 'loan.csv', $2, $3, $4) RETURNING id""", ledger, str(uuid4()), opening, day)
    assert await insert_transactions(conn, account_id=ledger, import_id=upload, transactions=rows) == 4
    assert await insert_transactions(conn, account_id=ledger, import_id=upload, transactions=rows) == 0
    summary, = await list_loans(conn, user_id=owner, kind="loan", status="active")
    assert summary["balance"] == 6700
    detail = await get_loan_activity(conn, user_id=owner, loan_id=loan, limit=20, offset=0)
    assert detail["interest_paid"] == 300
    second = next(row for row in detail["items"] if row["description"] == "Second instalment")
    assert (second["principal"], second["interest"], second["balance_owed"], second["amount"]) == (1800, 100, 6700, 1900)

    # The second file starts midway through the first file's last day.
    # Its opening already includes earlier payments on that date.
    from app.worker import _write_single_account_import

    followup = read_transactions((sample / "december.csv").read_bytes(), profile, default_currency="KES")
    followup[0]["txn_date"], followup[1]["txn_date"] = rows[-1]["txn_date"], today
    december = await conn.fetchval("""
        INSERT INTO statement_imports(account_id, file_name, storage_key)
        VALUES ($1, 'december.csv', $2) RETURNING id""", ledger, str(uuid4()))
    await _write_single_account_import(conn, import_id=december, account_id=ledger, transactions=followup)
    summary, = await list_loans(conn, user_id=owner, kind="loan", status="active")
    assert summary["balance"] == 6000
    detail = await get_loan_activity(conn, user_id=owner, loan_id=loan, limit=20, offset=0)
    assert detail["total"] == 5 and detail["interest_paid"] == 325


async def test_import_only_offers_selected_untracked_loan_sections(loan_db):
    from app.repositories.statement_imports import get_untracked_loan_sections

    conn = loan_db
    user = await conn.fetchval(
        """INSERT INTO users (email, first_name, last_name, password_hash)
           VALUES ($1, 'Test', 'Member', 'unused') RETURNING id""", f"member-{uuid4()}@example.com",
    )
    account = await conn.fetchval(
        """INSERT INTO accounts (user_id, nickname, account_type, provider, account_number)
           VALUES ($1, 'Member', 'sacco', 'Mentor Sacco', '12345678') RETURNING id""", user,
    )
    statement = await conn.fetchval(
        """INSERT INTO statement_imports (account_id, file_name, storage_key, status, row_count)
           VALUES ($1, 'member.pdf', 'sample', 'parsed', 1) RETURNING id""", account,
    )
    for name, role, selected in [("Savings", "spending", True), ("Unselected loan", "loan", False),
                                 ("Instant Loan", "loan", True)]:
        section = await conn.fetchval(
            """INSERT INTO sub_ledgers (account_id, name, balance_treatment, role)
               VALUES ($1, $2, 'deduction', $3) RETURNING id""", account, name, role,
        )
        if selected:
            await conn.execute("INSERT INTO statement_import_sub_ledgers (import_id, sub_ledger_id) VALUES ($1,$2)",
                               statement, section)

    async def balance_row(balance):
        await conn.execute(
            """INSERT INTO transactions (import_id, account_id, sub_ledger_id, source, txn_date, amount, direction,
                                         currency, balance_after)
               VALUES ($1, $2, $3, 'statement', CURRENT_DATE, 500, 'out', 'KES', $4)""",
            statement, account, section, balance,
        )

    async def sections():
        return await get_untracked_loan_sections(conn, import_id=statement, user_id=user)

    await balance_row(4500)
    rows = await sections()
    assert [(r["sub_ledger_id"], r["name"], r["balance"]) for r in rows] == [(section, "Instant Loan", 4500)]
    assert await get_untracked_loan_sections(conn, import_id=statement, user_id=uuid4()) == []
    await conn.execute("UPDATE statement_imports SET row_count = 2 WHERE id = $1", statement)
    assert (await sections())[0]["balance"] is None  # missing (deduplicated) row
    await balance_row(4000)
    assert (await sections())[0]["balance"] is None  # two different balances on the last day
    await conn.execute(
        """INSERT INTO loans_all (user_id, kind, lender_other, linked_sub_ledger_id, amount)
           VALUES ($1, 'loan', 'Mentor Sacco', $2, 5000)""", user, section,
    )
    assert await sections() == []
