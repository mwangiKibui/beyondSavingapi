"""Storage for statement-import category suggestions (ab-253): reads for
the preview, and the confirm step's writes. Functions take a pool or a
connection (same fetch/execute API); confirm passes one connection inside
a transaction so all its writes land or none do."""

from datetime import date
from uuid import UUID

import re

import asyncpg

from app.services.merchant_keys import phone_tail


async def get_import_for_preview(pool: asyncpg.Pool, *, import_id: UUID, user_id: UUID) -> dict | None:
    # Scoped through accounts.user_id, like every other import read, so a
    # guessed import id from another user is simply not found.
    row = await pool.fetchrow(
        """
        SELECT si.id, si.account_id, a.nickname AS account_nickname, a.provider,
               si.file_name, si.status, si.period_start, si.period_end, si.row_count, si.created_at,
               si.reviewed_at, si.allocated_at, si.error_detail, si.handled_at, a.user_id,
               -- ab-329: the sub-ledger the upload was for, when it was for exactly one.
               (SELECT CASE WHEN count(*) = 1 THEN (array_agg(sis.sub_ledger_id))[1] END
                FROM statement_import_sub_ledgers sis WHERE sis.import_id = si.id) AS sub_ledger_id
        FROM statement_imports si
        JOIN accounts a ON a.id = si.account_id
        WHERE si.id = $1 AND a.user_id = $2
        """,
        import_id,
        user_id,
    )
    return dict(row) if row else None


async def get_import_rows(
    pool: asyncpg.Pool | asyncpg.Connection,
    *,
    import_id: UUID,
    account_id: UUID,
    period_start: date | None,
    period_end: date | None,
) -> list[dict]:
    """Every transaction the statement covers, with its allocated total
    (summed on original_amount, as get_transaction does) and, when its
    allocations all use one category, that category_id - used for
    "already chosen in this statement".

    "Covers" means rows this import inserted, plus statement rows already
    on the same account within its period: a re-uploaded or overlapping
    statement has its rows skipped by dedupe (they stay linked to the
    earlier import), but the user still expects to see them. When the
    import was limited to chosen sub-ledgers, only those count. Manual
    entries never do."""
    rows = await pool.fetch(
        """
        -- No is_transfer column ships (docs/schema.sql is ahead): a row is
        -- a transfer leg when it has a transfer_group_id.
        SELECT t.id, t.txn_date, t.amount, t.currency, t.direction, t.description,
               (t.transfer_group_id IS NOT NULL) AS is_transfer,
               t.balance_after,
               t.account_id, t.handled_as, t.handled_reason, t.handling_dismissed, t.handling_accepted_at,
               t.sub_ledger_id, sl.name AS sub_ledger_name, sl.role AS sub_ledger_role,
               t.import_id, si.file_name, si.created_at AS import_created_at, acct.nickname AS account_nickname, acct.account_type,
               alloc.plan_allocations, alloc.apply_id, COALESCE(alloc.applied_here, false) AS applied_here,
               pair.id AS paired_transaction_id, pair.txn_date AS paired_txn_date,
               pair.account_nickname AS paired_account_nickname,
               COALESCE(alloc.total, 0) AS allocated,
               alloc.category_id, alloc.loan_id, alloc.loan_role, alloc.money_plan_entry_id, alloc.money_plan_id, alloc.transfer_reason_id, alloc.transfer_reason_name,
               alloc.source_account_id, alloc.source_sub_ledger_id, alloc.source_account_name, alloc.source_description, alloc.note,
               COALESCE(alloc.category_count, 0) AS category_count,
               COALESCE(alloc.has_uncategorised, false) AS has_uncategorised
        FROM transactions t
        LEFT JOIN LATERAL (
            SELECT SUM(al.original_amount) AS total,
                   jsonb_agg(jsonb_build_object(
                       'id', al.id, 'amount', al.original_amount, 'category_id', al.category_id,
                       'category_type', category.type, 'category_entry_type', category.entry_type,
                       'loan_id', al.loan_id, 'loan_role', al.loan_role, 'transfer_reason_id', al.transfer_reason_id,
                       'has_other_side', al.source_account_id IS NOT NULL OR al.source_sub_ledger_id IS NOT NULL,
                       'money_plan_entry_id', al.money_plan_entry_id, 'money_plan_id', al.money_plan_id
                   ) ORDER BY al.created_at, al.id) AS plan_allocations,
                   CASE WHEN COUNT(*) = COUNT(al.category_id) AND COUNT(DISTINCT al.category_id) = 1
                        THEN MIN(al.category_id::text)::uuid END AS category_id,
                   CASE WHEN COUNT(al.loan_id) = COUNT(*) AND COUNT(DISTINCT al.loan_id) = 1
                        AND COUNT(DISTINCT al.loan_role) = 1 THEN MIN(al.loan_id::text)::uuid END AS loan_id,
                   CASE WHEN COUNT(al.money_plan_id) = COUNT(*) AND COUNT(DISTINCT al.money_plan_id) = 1
                        THEN MIN(al.money_plan_id::text)::uuid END AS money_plan_id,
                   CASE WHEN COUNT(al.money_plan_entry_id) = COUNT(*) AND COUNT(DISTINCT al.money_plan_entry_id) = 1
                        THEN MIN(al.money_plan_entry_id::text)::uuid END AS money_plan_entry_id,
                   CASE WHEN COUNT(al.loan_role) = COUNT(*) AND COUNT(DISTINCT al.loan_role) = 1
                        THEN MIN(al.loan_role) END AS loan_role,
                   COUNT(DISTINCT al.category_id) AS category_count,
                   bool_or(al.category_id IS NULL) AS has_uncategorised,
                   -- ab-285: filed as a Funds transfer under one reason.
                   CASE WHEN COUNT(*) = COUNT(al.transfer_reason_id) AND COUNT(DISTINCT al.transfer_reason_id) = 1
                        THEN MIN(al.transfer_reason_id::text)::uuid END AS transfer_reason_id,
                   CASE WHEN COUNT(*) = COUNT(al.transfer_reason_id) AND COUNT(DISTINCT al.transfer_reason_id) = 1
                        THEN MIN(tr.name) END AS transfer_reason_name,
                   -- ab-282: the apply that filed the row, when one apply
                   -- made all its allocations; applied_here = from this
                   -- import's review (its "Decided" tab).
                   CASE WHEN COUNT(*) = COUNT(al.apply_id) AND COUNT(DISTINCT al.apply_id) = 1
                        THEN MIN(al.apply_id::text)::uuid END AS apply_id,
                   bool_or(ca.import_id = $1 AND ca.undone_at IS NULL) AS applied_here,
                   -- ab-288: a transfer's other side, for "Funds transfer -> X".
                   MIN(COALESCE(al.source_account_id, dest_sl.account_id)::text)::uuid AS source_account_id,
                   MIN(al.source_sub_ledger_id::text)::uuid AS source_sub_ledger_id,
                   MIN(sa.nickname) AS source_account_name,
                   MIN(al.source_description) AS source_description,
                   -- ab-288: the user's own words for the row.
                   MIN(al.note) FILTER (WHERE al.note <> '') AS note
            FROM allocations al
            LEFT JOIN categories category ON category.id = al.category_id
            LEFT JOIN category_applies ca ON ca.id = al.apply_id
            LEFT JOIN transfer_reasons tr ON tr.id = al.transfer_reason_id
            LEFT JOIN sub_ledgers dest_sl ON dest_sl.id = al.source_sub_ledger_id
            LEFT JOIN accounts sa ON sa.id = COALESCE(al.source_account_id, dest_sl.account_id)
            WHERE al.transaction_id = t.id
        ) alloc ON true
        JOIN accounts acct ON acct.id = t.account_id
        LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id
        LEFT JOIN statement_imports si ON si.id = t.import_id
        -- ab-281: the other leg of a transfer between the user's accounts.
        LEFT JOIN LATERAL (
            SELECT o.id, o.txn_date, oa.nickname AS account_nickname
            FROM transactions o
            JOIN accounts oa ON oa.id = o.account_id
            WHERE t.transfer_group_id IS NOT NULL AND o.transfer_group_id = t.transfer_group_id AND o.id <> t.id
            LIMIT 1
        ) pair ON true
        WHERE t.import_id = $1
           OR (
                t.account_id = $2
            AND t.source = 'statement'
            AND $3::date IS NOT NULL AND $4::date IS NOT NULL
            AND t.txn_date BETWEEN $3 AND $4
            AND (
                NOT EXISTS (SELECT 1 FROM statement_import_sub_ledgers s WHERE s.import_id = $1)
                OR t.sub_ledger_id IN (SELECT s.sub_ledger_id FROM statement_import_sub_ledgers s WHERE s.import_id = $1)
            )
           )
        ORDER BY t.txn_date, t.created_at, t.id
        """,
        import_id,
        account_id,
        period_start,
        period_end,
    )
    return [dict(row) for row in rows]


async def get_user_rules(pool: asyncpg.Pool, *, user_id: UUID, pairs: list[tuple[str, str]]) -> list[dict]:
    """The user's rules for the given (key_kind, key_value) pairs, in one
    query however many rows the statement has."""
    if not pairs:
        return []
    rows = await pool.fetch(
        """
        SELECT r.key_kind, r.key_value, r.provider, r.account_hash, r.direction, r.category_id,
               r.transfer_reason_id, r.label, r.user_entered_paybill, r.times_used, r.avg_amount, r.loan_id,
               dest.id AS other_account_id, dest.nickname AS other_account_name,
               CASE WHEN dest.id IS NOT NULL THEN sl.id END AS other_sub_ledger_id
        FROM user_category_rules r
        LEFT JOIN sub_ledgers sl ON sl.id = r.source_sub_ledger_id
        LEFT JOIN accounts dest ON dest.id = COALESCE(r.source_account_id, sl.account_id)
                               AND dest.user_id = r.user_id AND dest.is_active
        JOIN unnest($2::text[], $3::text[]) AS k(key_kind, key_value)
          ON k.key_kind = r.key_kind AND k.key_value = r.key_value
        WHERE r.user_id = $1
        """,
        user_id,
        [kind for kind, _ in pairs],
        [value for _, value in pairs],
    )
    return [dict(row) for row in rows]


async def get_active_import_loans(pool: asyncpg.Pool, *, user_id: UUID) -> list[dict]:
    rows = await pool.fetch(
        """
        SELECT l.id, l.kind, l.currency, l.linked_account_id, l.linked_sub_ledger_id,
               l.instalment, l.repayment_frequency, l.total_to_repay, l.opening_balance, l.amount,
               COALESCE(i.name, l.lender_other) AS lender,
               COALESCE(l.name, i.name, l.lender_other) AS display_name
        FROM loans l LEFT JOIN institutions i ON i.id = l.institution_id
        WHERE l.user_id = $1 AND l.status = 'active'
        """,
        user_id,
    )
    return [dict(row) for row in rows]


async def get_approved_directory(pool: asyncpg.Pool | asyncpg.Connection) -> list[dict]:
    """Every approved shared-list merchant, one row per key. A few hundred
    merchants, so matching happens in Python rather than per row in SQL."""
    rows = await pool.fetch(
        """
        SELECT m.id AS merchant_id, m.display_name, m.category_name, m.direction,
               k.key_kind, k.key_value, k.requires_text
        FROM merchant_directory m
        JOIN merchant_directory_keys k ON k.merchant_id = m.id AND k.direction = m.direction
        WHERE m.status = 'approved'
        """
    )
    return [dict(row) for row in rows]


async def get_directory_version(pool: asyncpg.Pool | asyncpg.Connection) -> tuple:
    """A cheap fingerprint of everything Directory.from_rows is built from
    (ab-300): counts catch deletes and status flips, the newest timestamps
    catch inserts, key replaces and edits. One row, no table data."""
    row = await pool.fetchrow(
        """
        SELECT (SELECT count(*) FILTER (WHERE status = 'approved') FROM merchant_directory) AS approved,
               (SELECT count(*) FROM merchant_directory) AS merchants,
               (SELECT max(GREATEST(created_at, updated_at, COALESCE(approved_at, created_at)))
                FROM merchant_directory) AS merchants_changed,
               (SELECT count(*) FROM merchant_directory_keys) AS keys,
               (SELECT max(created_at) FROM merchant_directory_keys) AS keys_changed,
               (SELECT count(*) FROM blocked_numbers) AS blocked,
               (SELECT max(created_at) FROM blocked_numbers) AS blocked_changed
        """
    )
    return tuple(row.values())


async def get_blocked_numbers(pool: asyncpg.Pool | asyncpg.Connection) -> list[dict]:
    rows = await pool.fetch("SELECT number_kind, number FROM blocked_numbers")
    return [dict(row) for row in rows]


async def get_owner(pool: asyncpg.Pool, *, user_id: UUID) -> dict:
    """The user's own name and account numbers (digits only), to spot
    money in they sent themselves (ab-285). Used in memory only."""
    user = await pool.fetchrow("SELECT first_name, last_name FROM users WHERE id = $1", user_id)
    numbers = await pool.fetch("SELECT id, nickname, account_number, account_type FROM accounts WHERE user_id = $1", user_id)
    digits = {r["id"]: re.sub(r"\D", "", r["account_number"] or "") for r in numbers}
    mpesa = {r["id"]: phone_tail(r["account_number"]) for r in numbers if r["account_type"] == "mobile_money"}
    return {
        "first_name": user["first_name"] if user else None,
        "last_name": user["last_name"] if user else None,
        # {account id: digits}, so a row's own account can be left out (ab-339).
        "account_numbers": {aid: n for aid, n in digits.items() if n},
        # ab-347: {M-Pesa account id: its number's last 9 digits}.
        "mpesa_numbers": {aid: n for aid, n in mpesa.items() if n},
        "account_names": {r["id"]: r["nickname"] for r in numbers},
    }


async def get_user_categories(pool: asyncpg.Pool, *, user_id: UUID) -> list[dict]:
    rows = await pool.fetch("SELECT id, name, type, entry_type, is_default FROM categories WHERE user_id = $1", user_id)
    return [dict(row) for row in rows]


# --- confirm (writes) -----------------------------------------------------

async def lock_transactions(conn: asyncpg.Connection, *, transaction_ids: list[UUID]) -> None:
    """Row locks until the confirm transaction ends, so two confirms of the
    same rows can't both see them unallocated and allocate twice."""
    await conn.execute(
        "SELECT 1 FROM transactions WHERE id = ANY($1::uuid[]) ORDER BY id FOR UPDATE", transaction_ids
    )


async def create_categories(
    conn: asyncpg.Connection, *, user_id: UUID, categories: list[tuple[str, str]]
) -> list[dict]:
    """Creates (name, type) categories. The caller has already matched
    names against the user's existing ones ignoring case; a clash anyway
    (a race) returns the existing row, unchanged, instead of failing the
    transaction. Uniqueness is idx_categories_user_type_lower_name
    (beyondSavingdb 000005), not the UNIQUE (user_id, name, type) that
    docs/schema.sql still shows."""
    if not categories:
        return []
    rows = await conn.fetch(
        """
        INSERT INTO categories (user_id, name, type)
        SELECT $1, name, type FROM unnest($2::text[], $3::text[]) AS c(name, type)
        ON CONFLICT (user_id, type, lower(name)) DO UPDATE SET name = categories.name
        RETURNING id, name, type
        """,
        user_id,
        [name for name, _ in categories],
        [category_type for _, category_type in categories],
    )
    return [dict(row) for row in rows]


async def upsert_rules(conn: asyncpg.Connection, *, user_id: UUID, rules: list[dict]) -> None:
    """One row per (key, account, direction, category): times_used grows by
    this confirm's row count and avg_amount stays a running average."""
    if not rules:
        return
    await conn.executemany(
        """
        INSERT INTO user_category_rules AS r
            (user_id, key_kind, key_value, provider, account_hash, direction, category_id,
             times_used, avg_amount, last_used_at, loan_id)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::int, round($9::numeric / $8::int, 2), now(), $10)
        ON CONFLICT ON CONSTRAINT user_category_rules_one_row_per_category DO UPDATE SET
            loan_id = CASE WHEN $11::boolean THEN EXCLUDED.loan_id ELSE r.loan_id END,
            times_used = r.times_used + EXCLUDED.times_used,
            avg_amount = round(
                (COALESCE(r.avg_amount, EXCLUDED.avg_amount) * r.times_used + $9::numeric)
                / (r.times_used + EXCLUDED.times_used), 2),
            last_used_at = now(),
            updated_at = now()
        """,
        [
            (user_id, r["key_kind"], r["key_value"], r["provider"], r["account_hash"], r["direction"],
             r["category_id"], r["times"], r["total"], r.get("loan_id"), "loan_id" in r)
            for r in rules
        ],
    )


async def set_rule_labels(conn: asyncpg.Connection, *, user_id: UUID, labels: list[dict]) -> None:
    """A label names the payee, so it goes on every category row for the
    key. user_entered_paybill is only ever kept on reference rows."""
    if not labels:
        return
    await conn.executemany(
        """
        UPDATE user_category_rules
        SET label = COALESCE($6, label),
            user_entered_paybill = CASE WHEN key_kind = 'reference'
                                        THEN COALESCE($7, user_entered_paybill)
                                        ELSE user_entered_paybill END,
            updated_at = now()
        WHERE user_id = $1 AND key_kind = $2 AND key_value = $3
          AND provider IS NOT DISTINCT FROM $4 AND direction = $5
        """,
        [
            (user_id, x["key_kind"], x["key_value"], x["provider"], x["direction"], x["label"],
             x["user_entered_paybill"])
            for x in labels
        ],
    )


async def set_person_label(
    conn: asyncpg.Connection, *, user_id: UUID, key_kind: str, key_value: str, provider: str | None,
    label: str | None,
) -> None:
    """ab-341: "Who is this?" - the user's private label for a person, on
    every remembered choice for them (both directions). None clears it."""
    await conn.execute(
        """
        UPDATE user_category_rules
        SET label = $5, updated_at = now()
        WHERE user_id = $1 AND key_kind = $2 AND key_value = $3 AND provider IS NOT DISTINCT FROM $4
        """,
        user_id, key_kind, key_value, provider, label,
    )


async def upsert_merchant_votes(conn: asyncpg.Connection, *, user_id: UUID, votes: list[dict]) -> None:
    """One vote per user per business name and direction; a later confirm
    replaces it. Read back by get_shared_votes - no admin step."""
    if not votes:
        return
    await conn.executemany(
        """
        INSERT INTO merchant_directory_votes (merchant_key, direction, user_id, category_name)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (merchant_key, direction, user_id) DO UPDATE
            SET category_name = EXCLUDED.category_name, updated_at = now()
        """,
        [(v["merchant_key"], v["direction"], user_id, v["category_name"]) for v in votes],
    )


async def upsert_number_votes(conn: asyncpg.Connection, *, user_id: UUID, votes: list[dict]) -> None:
    if not votes:
        return
    await conn.executemany(
        """
        INSERT INTO unknown_number_votes (number_kind, number, direction, user_id, category_name)
        VALUES ($1, $2, $3, $4, $5)
        ON CONFLICT (number_kind, number, direction, user_id) DO UPDATE
            SET category_name = EXCLUDED.category_name, updated_at = now()
        """,
        [(v["number_kind"], v["number"], v["direction"], user_id, v["category_name"]) for v in votes],
    )


async def mark_import_reviewed(conn: asyncpg.Connection, *, import_id: UUID):
    return await conn.fetchval(
        "UPDATE statement_imports SET reviewed_at = now() WHERE id = $1 RETURNING reviewed_at", import_id
    )


async def get_shared_votes(
    pool: asyncpg.Pool | asyncpg.Connection, *, name_keys: list[tuple], number_keys: list[tuple]
) -> dict[tuple, list[dict]]:
    """Vote totals per category (distinct users; category names grouped
    ignoring case) for the preview's rows, in two queries however many rows.

    name_keys:   [('name', merchant_key, direction)]
    number_keys: [(number_kind, number, direction)]
    Returns {key tuple: [{category_name, users}]} - counts only, never who."""
    out: dict[tuple, list[dict]] = {}
    if name_keys:
        rows = await pool.fetch(
            """
            SELECT v.merchant_key, v.direction, min(v.category_name) AS category_name,
                   count(DISTINCT v.user_id) AS users
            FROM merchant_directory_votes v
            JOIN unnest($1::text[], $2::text[]) AS k(merchant_key, direction)
              ON k.merchant_key = v.merchant_key AND k.direction = v.direction
            GROUP BY v.merchant_key, v.direction, lower(v.category_name)
            """,
            [k[1] for k in name_keys],
            [k[2] for k in name_keys],
        )
        for r in rows:
            out.setdefault(("name", r["merchant_key"], r["direction"]), []).append(
                {"category_name": r["category_name"], "users": r["users"]}
            )
    if number_keys:
        rows = await pool.fetch(
            """
            SELECT v.number_kind, v.number, v.direction, min(v.category_name) AS category_name,
                   count(DISTINCT v.user_id) AS users
            FROM unknown_number_votes v
            JOIN unnest($1::text[], $2::text[], $3::text[]) AS k(number_kind, number, direction)
              ON k.number_kind = v.number_kind AND k.number = v.number AND k.direction = v.direction
            GROUP BY v.number_kind, v.number, v.direction, lower(v.category_name)
            """,
            [k[0] for k in number_keys],
            [k[1] for k in number_keys],
            [k[2] for k in number_keys],
        )
        for r in rows:
            out.setdefault((r["number_kind"], r["number"], r["direction"]), []).append(
                {"category_name": r["category_name"], "users": r["users"]}
            )
    return out


# --- "use this from now on" (update_rule) ---------------------------------


async def get_rows_for_rule_update(pool: asyncpg.Pool, *, transaction_ids: list[UUID], user_id: UUID) -> list[dict]:
    """What's needed to key each row: its text, direction, amount and the
    account's provider. Scoped to the user."""
    rows = await pool.fetch(
        """
        SELECT t.id, t.description, t.direction, t.amount, a.provider
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        WHERE t.id = ANY($1::uuid[]) AND a.user_id = $2 AND t.import_id IS NOT NULL
        """,
        transaction_ids,
        user_id,
    )
    return [dict(r) for r in rows]


async def set_preferred_rules(pool: asyncpg.Pool, *, user_id: UUID, preferences: list[dict]) -> None:
    """Makes each chosen category the top one for its key: times_used is set
    one above the highest OTHER category for the same key/account/direction
    (and never below its own count + 1), so pick_rule suggests it next."""
    if not preferences:
        return
    await pool.executemany(
        """
        WITH others AS (
            SELECT COALESCE(max(o.times_used), 0) AS top
            FROM user_category_rules o
            WHERE o.user_id = $1 AND o.key_kind = $2 AND o.key_value = $3
              AND o.provider IS NOT DISTINCT FROM $4 AND o.account_hash IS NOT DISTINCT FROM $5
              AND o.direction = $6
              AND (o.category_id, o.transfer_reason_id) IS DISTINCT FROM ($7::uuid, $9::uuid)
        )
        INSERT INTO user_category_rules AS r
            (user_id, key_kind, key_value, provider, account_hash, direction, category_id, transfer_reason_id,
             source_account_id, source_sub_ledger_id, times_used, avg_amount, last_used_at, loan_id)
        SELECT $1, $2, $3, $4, $5, $6, $7, $9, $10, $11, others.top + 1, round($8::numeric, 2), now(), $12 FROM others
        ON CONFLICT ON CONSTRAINT user_category_rules_one_row_per_category DO UPDATE SET
            source_account_id = EXCLUDED.source_account_id,
            source_sub_ledger_id = EXCLUDED.source_sub_ledger_id,
            loan_id = CASE WHEN $13::boolean THEN EXCLUDED.loan_id ELSE r.loan_id END,
            times_used = GREATEST(r.times_used + 1,
                                  (SELECT top FROM others) + 1),
            avg_amount = round((COALESCE(r.avg_amount, $8::numeric) * r.times_used + $8::numeric)
                               / (r.times_used + 1), 2),
            last_used_at = now(),
            updated_at = now()
        """,
        [
            (user_id, p["key_kind"], p["key_value"], p["provider"], p["account_hash"], p["direction"],
             p.get("category_id"), p["amount"], p.get("transfer_reason_id"),
             p.get("source_account_id"), p.get("source_sub_ledger_id"), p.get("loan_id"), "loan_id" in p)
            for p in preferences
        ],
    )


async def learn_rules(pool: asyncpg.Pool, *, user_id: UUID, preferences: list[dict]) -> None:
    """ab-292: a choice made for one line counts one more use of that
    category for the key and folds its amount into the typical amount -
    without being forced to the top the way set_preferred_rules is, so a
    line choice only becomes the payee's default once it's the most used."""
    if not preferences:
        return
    await pool.executemany(
        """
        INSERT INTO user_category_rules AS r
            (user_id, key_kind, key_value, provider, account_hash, direction, category_id, transfer_reason_id,
             source_account_id, source_sub_ledger_id, times_used, avg_amount, last_used_at, loan_id)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $9, $10, $11, 1, round($8::numeric, 2), now(), $12)
        ON CONFLICT ON CONSTRAINT user_category_rules_one_row_per_category DO UPDATE SET
            source_account_id = EXCLUDED.source_account_id,
            source_sub_ledger_id = EXCLUDED.source_sub_ledger_id,
            loan_id = CASE WHEN $13::boolean THEN EXCLUDED.loan_id ELSE r.loan_id END,
            times_used = r.times_used + 1,
            avg_amount = round((COALESCE(r.avg_amount, $8::numeric) * r.times_used + $8::numeric)
                               / (r.times_used + 1), 2),
            last_used_at = now(),
            updated_at = now()
        """,
        [
            (user_id, p["key_kind"], p["key_value"], p["provider"], p["account_hash"], p["direction"],
             p.get("category_id"), p["amount"], p.get("transfer_reason_id"),
             p.get("source_account_id"), p.get("source_sub_ledger_id"), p.get("loan_id"), "loan_id" in p)
            for p in preferences
        ],
    )


# --- shared Till/Paybill -> name learning (ab-253 PR 4) ---------------------


async def get_learned_names(
    pool: asyncpg.Pool | asyncpg.Connection, *, numbers: list[tuple]
) -> dict[tuple, list[dict]]:
    """numbers: [(number_kind, number, direction)]. Returns
    {(kind, number, direction): [{name, users, last_seen}]} - distinct-user
    counts per name, never who."""
    if not numbers:
        return {}
    rows = await pool.fetch(
        """
        SELECT s.number_kind, s.number, s.direction, s.name,
               count(DISTINCT s.user_id) AS users, max(s.seen_at) AS last_seen
        FROM number_name_sightings s
        JOIN unnest($1::text[], $2::text[], $3::text[]) AS k(number_kind, number, direction)
          ON k.number_kind = s.number_kind AND k.number = s.number AND k.direction = s.direction
        GROUP BY s.number_kind, s.number, s.direction, s.name
        """,
        [n[0] for n in numbers],
        [n[1] for n in numbers],
        [n[2] for n in numbers],
    )
    out: dict[tuple, list[dict]] = {}
    for r in rows:
        out.setdefault((r["number_kind"], r["number"], r["direction"]), []).append(
            {"name": r["name"], "users": r["users"], "last_seen": r["last_seen"]}
        )
    return out


async def record_name_sightings(conn: asyncpg.Connection, *, user_id: UUID, sightings: list[dict]) -> None:
    """One row per user per number: the latest name they saw replaces it."""
    if not sightings:
        return
    await conn.executemany(
        """
        INSERT INTO number_name_sightings (number_kind, number, direction, user_id, name)
        VALUES ($1, $2, $3, $4, $5)
        ON CONFLICT (number_kind, number, direction, user_id) DO UPDATE
            SET name = EXCLUDED.name, seen_at = now()
        """,
        [(s["number_kind"], s["number"], s["direction"], user_id, s["name"][:120]) for s in sightings],
    )


async def add_users_number_keys(conn: asyncpg.Connection, *, keys: list[dict]) -> None:
    """Numbers users taught the list. A number already owned (one owner per
    key) is left alone."""
    if not keys:
        return
    await conn.executemany(
        """
        INSERT INTO merchant_directory_keys (merchant_id, direction, key_kind, key_value, requires_text, added_from)
        VALUES ($1, $2, $3, $4, false, 'users')
        ON CONFLICT ON CONSTRAINT merchant_directory_keys_one_owner DO NOTHING
        """,
        [(k["merchant_id"], k["direction"], k["key_kind"], k["key_value"]) for k in keys],
    )
