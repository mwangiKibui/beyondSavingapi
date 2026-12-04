"""Private transfer rules preserve the saved account through a change and undo."""
import json
import os
from uuid import uuid4

import asyncpg
import pytest

from app.repositories.category_suggestions import get_user_rules, set_preferred_rules
from app.repositories.payee_groups import get_rule_rows, restore_snapshot


async def test_rule_destinations_round_trip_through_undo_and_account_deactivation():
    dsn = os.environ.get("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated test database")
    conn = await asyncpg.connect(dsn)
    tx = conn.transaction()
    await tx.start()
    try:
        owner = await conn.fetchval(
            """INSERT INTO users (email, first_name, last_name, password_hash)
               VALUES ($1, 'Test', 'Member', 'unused') RETURNING id""", f"{uuid4()}@example.com",
        )
        account = await conn.fetchval(
            """INSERT INTO accounts (user_id, account_type, nickname, account_number)
               VALUES ($1, 'sacco', 'Savings', '1000') RETURNING id""", owner,
        )
        ledger = await conn.fetchval(
            "INSERT INTO sub_ledgers (account_id, name, balance_treatment) VALUES ($1,'Shares','addition') RETURNING id",
            account,
        )
        reason = await conn.fetchval(
            "INSERT INTO transfer_reasons (user_id, name) VALUES ($1, 'Transfer') RETURNING id", owner,
        )
        key = dict(key_kind="name", key_value="EXAMPLE", provider=None, account_hash=None, direction="out")
        pref = dict(**key, transfer_reason_id=reason, amount=100)

        async def read():
            return (await get_user_rules(conn, user_id=owner, pairs=[("name", "EXAMPLE")]))[0]

        await set_preferred_rules(conn, user_id=owner, preferences=[dict(pref, source_sub_ledger_id=ledger)])
        original = await get_rule_rows(conn, user_id=owner, rule_keys=[key])
        snapshot = json.loads(json.dumps({"rule_keys": [key], "rules": original}, default=str))
        await set_preferred_rules(conn, user_id=owner, preferences=[dict(pref, source_account_id=account)])
        assert (await read())["other_sub_ledger_id"] is None
        await restore_snapshot(conn, user_id=owner, snapshot=snapshot)
        restored = await read()
        assert (restored["other_account_id"], restored["other_sub_ledger_id"]) == (account, ledger)
        await conn.execute("UPDATE accounts SET is_active = false WHERE id = $1", account)
        disabled = await read()
        assert disabled["other_account_id"] is None and disabled["other_sub_ledger_id"] is None
        assert disabled["transfer_reason_id"] == reason
    finally:
        await tx.rollback()
        await conn.close()
