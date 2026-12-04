"""Lender identity and layout isolation for loan statement uploads."""

from uuid import uuid4

from tests import test_loan_opening_balance

loan_db = test_loan_opening_balance.loan_db


async def test_waiting_lender_uploads_resolve_the_owned_ledger_and_directory_lender(loan_db):
    from app.repositories.statement_imports import (
        create_statement_import, get_import_for_layout, get_import_for_processing, get_waiting_import,
        list_awaiting_support, list_waiting_imports, wait_for_lender_layout,
    )

    conn = loan_db
    owner = await conn.fetchval(
        """INSERT INTO users (email, first_name, last_name, password_hash)
           VALUES ($1, 'Loan', 'Test', 'unusable') RETURNING id""", f"loan-test-{uuid4()}@example.com",
    )
    name = f"Lender {uuid4()}"
    ledger = await conn.fetchval(
        """INSERT INTO accounts (user_id, account_type, nickname, account_number, provider)
           VALUES ($1, 'loan', 'Debt ledger', $2, $3) RETURNING id""", owner, str(uuid4()), name,
    )
    loan = await conn.fetchval(
        """INSERT INTO loans_all (user_id, kind, lender_other, amount, ledger_account_id)
           VALUES ($1, 'loan', $2, 1000, $3) RETURNING id""", owner, name, ledger,
    )
    upload = uuid4()
    await create_statement_import(conn, import_id=upload, account_id=ledger, file_name="loan.csv", storage_key="test")
    assert await wait_for_lender_layout(conn, import_id=upload, profile_id=None)
    assert not await wait_for_lender_layout(conn, import_id=upload, profile_id=None)
    record = await get_import_for_processing(conn, import_id=upload)
    assert record["institution_id"] is None and record["is_loan_ledger"]
    assert await get_import_for_layout(conn, import_id=upload, user_id=uuid4()) is None
    lender = await conn.fetchval(
        "INSERT INTO institutions (name, type) VALUES ($1, 'digital_lender') RETURNING id", name.upper(),
    )
    assert upload in await list_waiting_imports(conn, institution_id=lender, is_loan_ledger=True)
    assert (await get_waiting_import(conn, import_id=upload))["institution_id"] == lender

    # A second directory institution with the same name is ambiguous until
    # the actual institution is selected on the loan.
    other = await conn.fetchval(
        "INSERT INTO institutions (name, type) VALUES ($1, 'bank') RETURNING id", name,
    )
    assert upload not in await list_waiting_imports(conn, institution_id=other, is_loan_ledger=True)
    assert upload not in await list_waiting_imports(conn, institution_id=lender, is_loan_ledger=True)
    await conn.execute("UPDATE loans_all SET institution_id=$2, lender_other=NULL WHERE id=$1", loan, lender)
    record = await get_import_for_processing(conn, import_id=upload)
    assert record["provider"] == name.upper() and record["institution_id"] == lender
    assert (await get_import_for_layout(conn, import_id=upload, user_id=owner))["is_loan_ledger"]
    assert upload in await list_waiting_imports(conn, institution_id=lender, is_loan_ledger=True)
    assert upload not in await list_waiting_imports(conn, institution_id=other, is_loan_ledger=True)
    assert upload not in await list_waiting_imports(conn, institution_id=lender, is_loan_ledger=False)
    waiting, _ = await list_awaiting_support(conn, limit=100, offset=0)
    assert next(item for item in waiting if item["id"] == upload)["institution_id"] == lender


async def test_restoring_a_loan_layout_preserves_cash_layout_with_identical_headings(loan_db):
    from app.repositories.statement_profiles import retire_other_active

    institution = await loan_db.fetchval("INSERT INTO institutions (name, type) VALUES ($1, 'bank') RETURNING id", str(uuid4()))

    async def layout(version, role):
        return await loan_db.fetchval(
            """INSERT INTO statement_profiles (institution_id, fingerprint, version, profile, source, status)
               VALUES ($1, 'identical', $2, jsonb_build_object('table', jsonb_build_object('columns',
                   jsonb_build_array(jsonb_build_object('role', $3::text)))), 'admin', 'active') RETURNING id""",
            institution, version, role,
        )

    cash = await layout(1, "balance")
    old = await layout(2, "balance_owed")
    chosen = await layout(3, "balance_owed")
    retired = await retire_other_active(loan_db, institution_id=institution, fingerprint="identical", keep_id=chosen)
    assert retired == [old]
    assert await loan_db.fetchval("SELECT status FROM statement_profiles WHERE id=$1", cash) == "active"
