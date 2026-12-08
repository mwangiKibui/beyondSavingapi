from datetime import date
from uuid import UUID

import asyncpg

from app.parsers.base import ParsedTransaction
from app.repositories.closed_periods import closed_import_sql, in_open_period_sql

# Whitelisted (not user-supplied directly - FastAPI/Pydantic Literal already
# constrains sort_by/sort_dir before this is reached, but keeping the SQL
# fragment itself off free-form user input is worth the belt-and-braces,
# matching app/repositories/accounts.py's _SORT_COLUMNS convention).
_SORT_COLUMNS = {
    "txn_date": "txn_date",
    "amount": "amount",
}


async def lock_allocation_rows(conn, *, user_id: UUID, transaction_ids: list[UUID]) -> None:
    """Lock in stable order before the next query reads mutable allocation totals."""
    await conn.execute(
        """SELECT t.id FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE a.user_id = $1 AND t.id = ANY($2::uuid[]) ORDER BY t.id FOR UPDATE OF t""",
        user_id, transaction_ids,
    )


async def insert_transactions(
    pool: asyncpg.Pool,
    *,
    account_id: UUID,
    import_id: UUID,
    transactions: list[ParsedTransaction],
    sub_ledger_id: UUID | None = None,
) -> int:
    """Bulk-inserts a parser's output against one account, silently
    skipping any row whose (account_id, dedupe_hash) already exists -
    the case where an overlapping/re-uploaded statement covers a
    transaction this account already has (see docs/schema.sql's
    UNIQUE (account_id, dedupe_hash), and ab-43). Returns the number of
    rows actually inserted (i.e. excluding skipped duplicates).

    `sub_ledger_id` tags every inserted row as belonging to one of the
    account's sub-ledgers (ab-119) - left None for the vast majority of
    accounts, which don't have any.
    """
    if not transactions:
        return 0

    rows = await pool.fetch(
        """
        INSERT INTO transactions (
            account_id, import_id, sub_ledger_id, source, txn_date, amount, currency,
            direction, counterparty, description, balance_after, dedupe_hash, loan_principal, loan_interest
        )
        SELECT $1, $2, $3, 'statement', * FROM UNNEST(
            $4::date[], $5::numeric[], $6::text[], $7::text[],
            $8::text[], $9::text[], $10::numeric[], $11::text[], $12::numeric[], $13::numeric[]
        )
        ON CONFLICT (account_id, dedupe_hash) WHERE deleted_at IS NULL DO NOTHING
        RETURNING id
        """,
        account_id,
        import_id,
        sub_ledger_id,
        [txn["txn_date"] for txn in transactions],
        [txn["amount"] for txn in transactions],
        [txn["currency"] for txn in transactions],
        [txn["direction"] for txn in transactions],
        [txn["counterparty"] for txn in transactions],
        [txn["description"] for txn in transactions],
        [txn["balance_after"] for txn in transactions],
        [txn["dedupe_hash"] for txn in transactions],
        [txn.get("principal") for txn in transactions],
        [txn.get("interest") for txn in transactions],
    )
    return len(rows)


async def insert_manual_transactions(
    pool: asyncpg.Pool,
    *,
    account_ids: list[UUID],
    sub_ledger_ids: list[UUID | None],
    txn_dates: list[date],
    amounts: list[float],
    currencies: list[str],
    directions: list[str],
    descriptions: list[str | None],
    client_ids: list[UUID | None] | None = None,
) -> list[dict]:
    """Bulk-inserts manual entries (ab-48) - source='manual', with
    import_id, dedupe_hash, and balance_after all NULL per
    beyondSavingdb's own schema comment on the transactions table.
    Unlike insert_transactions' statement path, manual entries are never
    deduplicated by content. A supplied draft UUID prevents replaying the same entry.
    """
    rows = await pool.fetch(
        """
        INSERT INTO transactions (
            id, account_id, sub_ledger_id, source, txn_date, amount, currency, direction, description
        )
        SELECT COALESCE(client_id, gen_random_uuid()), account_id, sub_ledger_id, 'manual', txn_date, amount, currency, direction, description
        FROM UNNEST(
            $1::uuid[], $2::uuid[], $3::date[], $4::numeric[], $5::text[], $6::text[], $7::text[], $8::uuid[]
        ) AS t(account_id, sub_ledger_id, txn_date, amount, currency, direction, description, client_id)
        RETURNING id, account_id, txn_date, amount, currency, direction, counterparty, description,
                  balance_after, import_id, sub_ledger_id
        """,
        account_ids,
        sub_ledger_ids,
        txn_dates,
        amounts,
        currencies,
        directions,
        descriptions,
        client_ids if client_ids is not None else [None] * len(account_ids),
    )
    return [dict(row) for row in rows]


async def get_transaction(pool: asyncpg.Pool, *, transaction_id: UUID, user_id: UUID) -> dict | None:
    """Single-transaction detail (ab-52), scoped to the owning user via the
    same accounts join as get_account. Status derivation (ab-61) sums each
    allocation's original_amount (the transaction's own currency - see
    get_allocations' own comment on why original, not the budget-converted
    amount) against the transaction's amount: 'reconciled' once it's fully
    covered, 'partial' once some but not all of it is, 'unreconciled' with
    nothing allocated yet. NUMERIC arithmetic in Postgres is exact decimal,
    so no floating-point epsilon is needed here (unlike the equivalent
    dummy/local check on the frontend, which sums IEEE-754 floats).
    """
    row = await pool.fetchrow(
        f"""
        SELECT
            t.id, t.account_id, t.txn_date, t.amount, t.currency, t.direction,
            t.counterparty, t.description, t.balance_after, t.import_id, t.handled_as,
            t.sub_ledger_id, sl.name AS sub_ledger_name, sl.role AS sub_ledger_role, a.account_type,
            CASE
                WHEN COALESCE(alloc.total, 0) >= t.amount THEN 'reconciled'
                WHEN COALESCE(alloc.total, 0) > 0 THEN 'partial'
                ELSE 'unreconciled'
            END AS status,
            -- ab-169: the closed statement whose period holds this date.
            {closed_import_sql("t")} AS closed_import_id
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id
        LEFT JOIN LATERAL (
            SELECT SUM(al.original_amount) AS total FROM allocations al WHERE al.transaction_id = t.id
        ) alloc ON true
        WHERE t.id = $1 AND a.user_id = $2
        """,
        transaction_id,
        user_id,
    )
    return dict(row) if row else None


async def get_allocations(pool: asyncpg.Pool, *, transaction_id: UUID) -> list[dict]:
    """A transaction's allocation breakdown (ab-52) - each split's category
    (LEFT JOIN, since category_id is nullable per ab-124: a null-category
    allocation is a deliberate "reconciled, no category" row, not a
    missing one), amount, and optional note. Caller must already have
    confirmed transaction ownership (see get_transaction).

    Includes both `amount`/`currency` (budget-converted, per
    product-brief.html's "Reconciliation vs. budget math use different
    amounts" decision) and `original_amount`/`original_currency` (the
    transaction's own currency, ab-130) plus `created_at` (ab-130), for
    callers like the reconciliation-history view that need the
    transaction-currency figure and when each split was made.

    Also includes a transfer-shaped split's own fields (ab-134): the
    reason's name (LEFT JOIN, since transfer_reason_id is nullable - most
    splits are categorized/no-category, not transfers) and the source's
    display name, resolved here so the frontend never needs a second
    round-trip - a source is exactly one of a tracked account (name via
    LEFT JOIN), a tracked sub-ledger (name via LEFT JOIN), or a free-text
    description, per the mutual-exclusivity the API enforces on write.
    """
    rows = await pool.fetch(
        """
        SELECT al.id, al.loan_id, al.money_plan_entry_id, al.money_plan_id,
               COALESCE(al.loan_role, CASE WHEN t.direction = 'in' AND t.handled_as = 'loan'
                    AND al.category_id IS NULL AND al.transfer_reason_id IS NULL THEN 'payout' END) AS loan_role,
               COALESCE(al.loan_role IN ('payout','overdraft_repayment'), false) AS excluded_from_income_and_spending,
               al.category_id, c.name AS category_name,
               -- ab-286: money in under an expense category is a refund.
               COALESCE(t.direction = 'in' AND c.type = 'expense', false) AS is_refund,
               al.transfer_reason_id, tr.name AS transfer_reason_name,
               al.source_account_id, sa.nickname AS source_account_name,
               al.source_sub_ledger_id, ssl.name AS source_sub_ledger_name,
               al.source_description,
               al.amount, al.currency, al.original_amount, al.original_currency,
               al.note, al.created_at
        FROM allocations al
        JOIN transactions t ON t.id = al.transaction_id
        LEFT JOIN categories c ON c.id = al.category_id
        LEFT JOIN transfer_reasons tr ON tr.id = al.transfer_reason_id
        LEFT JOIN accounts sa ON sa.id = al.source_account_id
        LEFT JOIN sub_ledgers ssl ON ssl.id = al.source_sub_ledger_id
        WHERE al.transaction_id = $1
        ORDER BY al.created_at
        """,
        transaction_id,
    )
    return [dict(row) for row in rows]


async def insert_allocations(
    pool: asyncpg.Pool,
    *,
    transaction_id: UUID,
    category_ids: list[UUID | None],
    transfer_reason_ids: list[UUID | None],
    source_account_ids: list[UUID | None],
    source_sub_ledger_ids: list[UUID | None],
    source_descriptions: list[str | None],
    amounts: list[float],
    currency: str,
    notes: list[str | None],
    loan_ids: list[UUID | None] | None = None,
    loan_roles: list[str | None] | None = None,
    money_plan_entry_ids: list[UUID | None] | None = None,
    money_plan_ids: list[UUID | None] | None = None,
) -> None:
    """Creates one or more allocation splits for a transaction (ab-57) -
    each a full row (category_id nullable per ab-124 for a "reconciled, no
    category" split), original_amount/original_currency always the
    transaction's own currency. amount/currency (the budget-converted
    figure) are set equal to original for now, fx_rate left at its column
    default of 1 - no FX conversion or budget-plan routing exists yet
    (those are separate, not-yet-built BE tickets).

    A split can instead be transfer-shaped (ab-134): transfer_reason_id
    set instead of category_id, plus its source (one of source_account_id,
    source_sub_ledger_id, or source_description). Caller must already
    have validated ownership, the over-allocation guard (ab-59), the
    category-type-vs-direction guard (ab-60, skipped for a transfer-shaped
    split), and the category/transfer_reason mutual-exclusivity + single-
    source checks (ab-134).
    """
    await pool.execute(
        """
        INSERT INTO allocations (
            transaction_id, category_id, transfer_reason_id, source_account_id,
            source_sub_ledger_id, source_description, original_amount, original_currency,
            amount, currency, note, loan_id, loan_role, money_plan_entry_id, money_plan_id
        )
        SELECT $1, category_id, transfer_reason_id, source_account_id, source_sub_ledger_id,
               source_description, amount, $8, amount, $8, note, loan_id, loan_role, money_plan_entry_id, money_plan_id
        FROM UNNEST($2::uuid[], $3::uuid[], $4::uuid[], $5::uuid[], $6::text[], $7::numeric[], $9::text[],
                    $10::uuid[], $11::text[], $12::uuid[], $13::uuid[])
            AS t(category_id, transfer_reason_id, source_account_id, source_sub_ledger_id,
                 source_description, amount, note, loan_id, loan_role, money_plan_entry_id, money_plan_id)
        """,
        transaction_id,
        category_ids,
        transfer_reason_ids,
        source_account_ids,
        source_sub_ledger_ids,
        source_descriptions,
        amounts,
        currency,
        notes, loan_ids, loan_roles, money_plan_entry_ids, money_plan_ids,
    )


async def update_allocation(
    pool: asyncpg.Pool,
    *,
    allocation_id: UUID,
    transaction_id: UUID,
    category_id: UUID | None,
    amount: float,
    note: str | None,
    change_loan: bool = False, loan_id: UUID | None = None, loan_role: str | None = None,
    change_plan_entry: bool = False, money_plan_entry_id: UUID | None = None,
    change_plan: bool = False, money_plan_id: UUID | None = None,
) -> None:
    """Overwrites one split's category, amount, and note (ab-155) with the
    caller's already-merged values - a field the request didn't send is
    passed through unchanged, not as NULL. amount and original_amount move
    together, same "no FX yet" convention as insert_allocations. Transfer
    fields are left alone: editing a transfer-shaped split's reason or
    source isn't supported (remove it and re-reconcile instead). A split
    changed by hand leaves its bulk apply (apply_id), so undoing that
    apply never removes it (ab-282). Caller must already have confirmed
    ownership and run the same guards as create.
    """
    await pool.execute(
        """
        UPDATE allocations
        SET category_id = $3, original_amount = $4, amount = $4, note = $5, apply_id = NULL,
            loan_id = CASE WHEN $6 THEN $7 ELSE loan_id END, loan_role = CASE WHEN $6 THEN $8 ELSE loan_role END,
            money_plan_entry_id = CASE WHEN $9 THEN $10 ELSE money_plan_entry_id END,
            money_plan_id = CASE WHEN $11 THEN $12 ELSE money_plan_id END
        WHERE id = $1 AND transaction_id = $2
        """,
        allocation_id,
        transaction_id,
        category_id,
        amount,
        note, change_loan, loan_id, loan_role, change_plan_entry, money_plan_entry_id, change_plan, money_plan_id,
    )


async def delete_allocation(pool: asyncpg.Pool, *, allocation_id: UUID, transaction_id: UUID) -> bool:
    """Removes one split (ab-155). Returns False when no split with this id
    belongs to this transaction, so the caller can 404. Caller must
    already have confirmed transaction ownership.
    """
    result = await pool.execute(
        "DELETE FROM allocations WHERE id = $1 AND transaction_id = $2",
        allocation_id,
        transaction_id,
    )
    return result != "DELETE 0"


async def delete_allocations_for_transaction(pool: asyncpg.Pool, *, transaction_id: UUID) -> int:
    """Clears every split on a transaction (ab-155), returning it to
    unreconciled. Returns how many were removed - zero is not an error.
    Caller must already have confirmed transaction ownership.
    """
    result = await pool.execute("DELETE FROM allocations WHERE transaction_id = $1", transaction_id)
    return int(result.split()[-1])


async def get_transactions_with_allocated(
    pool: asyncpg.Pool, *, transaction_ids: list[UUID], user_id: UUID
) -> list[dict]:
    """Many transactions at once (ab-58), each with its own already-allocated
    sum - one query (LEFT JOIN LATERAL, same pattern as get_transaction)
    instead of N+1 for what could be a large bulk selection. Scoped to the
    owning user; a requested id that doesn't exist or isn't owned by this
    user is simply absent from the result, same convention as
    get_categories_by_ids - caller compares the count/ids back against
    what was requested.
    """
    rows = await pool.fetch(
        """
        SELECT
            t.id, t.import_id, t.txn_date, t.amount, t.currency, t.direction, a.account_type, sl.role AS sub_ledger_role,
            COALESCE(alloc.total, 0) AS allocated
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id
        LEFT JOIN LATERAL (
            SELECT SUM(al.original_amount) AS total FROM allocations al WHERE al.transaction_id = t.id
        ) alloc ON true
        WHERE t.id = ANY($1::uuid[]) AND a.user_id = $2
        """,
        transaction_ids,
        user_id,
    )
    return [dict(row) for row in rows]


async def insert_bulk_allocations(
    pool: asyncpg.Pool,
    *,
    transaction_ids: list[UUID],
    category_ids: list[UUID | None],
    amounts: list[float],
    currencies: list[str],
    loan_ids: list[UUID | None] | None = None,
    loan_roles: list[str | None] | None = None,
) -> None:
    """One allocation per transaction, across many transactions at once
    (ab-58) - unlike insert_allocations (splits within a single
    transaction, one shared currency), each row here can belong to a
    different transaction with its own currency. original_amount/
    original_currency always the transaction's own currency; amount/
    currency (budget-converted) set equal to original for now, same "no
    FX yet" convention as insert_allocations. note is always NULL - bulk
    reconciliation doesn't collect one. Caller must already have
    validated ownership, computed each amount as that transaction's own
    remaining balance, and applied the category-type-vs-direction guard.
    """
    await pool.execute(
        """
        INSERT INTO allocations (transaction_id, category_id, original_amount, original_currency, amount, currency, loan_id, loan_role)
        SELECT transaction_id, category_id, amount, currency, amount, currency, loan_id, loan_role
        FROM UNNEST($1::uuid[], $2::uuid[], $3::numeric[], $4::text[], $5::uuid[], $6::text[])
            AS t(transaction_id, category_id, amount, currency, loan_id, loan_role)
        """,
        transaction_ids,
        category_ids,
        amounts,
        currencies, loan_ids, loan_roles,
    )


async def list_transactions(
    pool: asyncpg.Pool,
    *,
    user_id: UUID,
    account_id: UUID | None,
    from_date: date | None,
    to_date: date | None,
    direction: str | None,
    status: str | None,
    import_id: UUID | None,
    search: str | None,
    page: int,
    page_size: int,
    sort_by: str,
    sort_dir: str,
    repayment_currency: str | None = None,
) -> tuple[list[dict], int]:
    # balance_after: returned as-is, genuinely NULL for a manual entry
    # (ab-48) since there's no parsed statement to derive it from. No
    # computed running-balance fallback exists for that case - whoever
    # builds one must group by sub_ledger_id first (see ab-119's note on
    # this ticket - a fallback replayed across a whole sub-ledger
    # account's mixed sequences would be wrong).
    #
    # import_id, when given, is the ONLY filter that applies (besides
    # user ownership) - "show me everything this one upload produced,"
    # not a narrower browse combined with whatever other filters happen
    # to be set - matching ab-49's already-shipped UI behavior against
    # mock data.
    # "This upload" is the same set of rows its review lists
    # (category_suggestions.get_import_rows): the rows it created, plus
    # statement rows already on the account for its period - a re-upload's
    # rows were deduped and still carry the first upload's import_id.
    # allocated (via the LATERAL join) is computed once and reused both for
    # the status column and the status_filter branch below - see
    # get_transaction's own comment on the reconciled/partial/unreconciled
    # derivation (ab-61) and why no float epsilon is needed here.
    base_query = f"""
        WITH transaction_data AS (
            SELECT
                t.id, t.account_id, t.txn_date, t.amount, t.currency, t.direction,
                t.counterparty, t.description, t.balance_after, t.import_id,
                t.sub_ledger_id, sl.name AS sub_ledger_name,
                COALESCE(alloc.category_names, ARRAY[]::text[]) ||
                    CASE WHEN alloc.has_payout OR (t.direction = 'in' AND t.handled_as = 'loan')
                         THEN ARRAY['Borrowed'] ELSE ARRAY[]::text[] END AS category_names,
                COALESCE(alloc.transfer_names, ARRAY[]::text[]) AS transfer_names,
                COALESCE(alloc.has_no_category, false) AND t.handled_as IS NULL AS has_no_category,
                CASE
                    WHEN COALESCE(alloc.total, 0) >= t.amount THEN 'reconciled'
                    WHEN COALESCE(alloc.total, 0) > 0 THEN 'partial'
                    ELSE 'unreconciled'
                END AS status
            FROM transactions t
            JOIN accounts a ON a.id = t.account_id
            LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id
            LEFT JOIN LATERAL (
                SELECT SUM(al.original_amount) AS total,
                       array_agg(DISTINCT c.name ORDER BY c.name) FILTER (WHERE c.name IS NOT NULL) AS category_names,
                       array_agg(DISTINCT tr.name ORDER BY tr.name) FILTER (WHERE tr.name IS NOT NULL) AS transfer_names,
                       bool_or(al.loan_role = 'payout') AS has_payout,
                       bool_or(al.category_id IS NULL AND al.transfer_reason_id IS NULL
                               AND al.loan_role IS DISTINCT FROM 'payout') AS has_no_category
                FROM allocations al
                LEFT JOIN categories c ON c.id = al.category_id
                LEFT JOIN transfer_reasons tr ON tr.id = al.transfer_reason_id
                WHERE al.transaction_id = t.id
            ) alloc ON true
            WHERE a.user_id = $1
              AND ($9::text IS NULL OR (
                t.direction = 'out' AND t.currency = $9 AND t.amount > 0 AND COALESCE(alloc.total, 0) = 0
                AND t.transfer_group_id IS NULL AND t.handled_as IS NULL AND {in_open_period_sql()}
                AND a.account_type NOT IN ('loan', 'overdraft') AND sl.role IS DISTINCT FROM 'loan'
              ))
              AND (
                ($8::uuid IS NOT NULL AND (
                  t.import_id = $8
                  OR EXISTS (
                    SELECT 1 FROM statement_imports si
                    WHERE si.id = $8
                      AND si.account_id = t.account_id
                      AND t.source = 'statement'
                      AND si.period_start IS NOT NULL AND si.period_end IS NOT NULL
                      AND t.txn_date BETWEEN si.period_start AND si.period_end
                      AND (
                        NOT EXISTS (SELECT 1 FROM statement_import_sub_ledgers s WHERE s.import_id = $8)
                        OR t.sub_ledger_id IN (
                          SELECT s.sub_ledger_id FROM statement_import_sub_ledgers s WHERE s.import_id = $8
                        )
                      )
                  )
                ))
                OR (
                  $8::uuid IS NULL
                  AND ($2::uuid IS NULL OR t.account_id = $2)
                  AND ($3::date IS NULL OR t.txn_date >= $3)
                  AND ($4::date IS NULL OR t.txn_date <= $4)
                  AND ($5::text IS NULL OR t.direction = $5)
                  AND (
                    $6::text IS NULL
                    OR ($6 = 'reconciled' AND COALESCE(alloc.total, 0) >= t.amount)
                    OR ($6 = 'partial' AND COALESCE(alloc.total, 0) > 0 AND COALESCE(alloc.total, 0) < t.amount)
                    OR ($6 = 'unreconciled' AND COALESCE(alloc.total, 0) = 0)
                  )
                  AND (
                    $7::text IS NULL
                    OR t.description ILIKE '%' || $7 || '%'
                    OR t.counterparty ILIKE '%' || $7 || '%'
                  )
                )
              )
        )
        SELECT * FROM transaction_data
    """
    params = [user_id, account_id, from_date, to_date, direction, status, search, import_id, repayment_currency]

    count_row = await pool.fetchrow(
        f"SELECT COUNT(*) AS total FROM ({base_query}) counted", *params
    )
    total = count_row["total"]

    sort_column = _SORT_COLUMNS[sort_by]
    order_direction = "ASC" if sort_dir == "asc" else "DESC"
    paged_query = f"""
        {base_query}
        ORDER BY {sort_column} {order_direction}, id
        LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}
    """
    rows = await pool.fetch(paged_query, *params, page_size, (page - 1) * page_size)

    return [dict(row) for row in rows], total


async def lock_transaction_for_delete(conn: asyncpg.Connection, *, transaction_id: UUID, user_id: UUID) -> dict | None:
    """ab-342: the user's live row, locked - with what decides whether it can
    be deleted (a statement row can't) and whether it's a paired transfer."""
    row = await conn.fetchrow(
        """
        SELECT t.id, t.import_id, t.handled_as, t.transfer_group_id
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        WHERE t.id = $1 AND a.user_id = $2
        FOR UPDATE OF t
        """,
        transaction_id,
        user_id,
    )
    return dict(row) if row else None


async def soft_delete_transaction(conn: asyncpg.Connection, *, transaction_id: UUID) -> None:
    """ab-342: `transactions` is a live-row view (beyondSavingdb 000041), so
    the row - and, through every query's join, its allocations - drop out
    of lists, reports, balances and search. Nothing is removed."""
    await conn.execute("UPDATE transactions SET deleted_at = now() WHERE id = $1", transaction_id)


async def lock_deleted_manual_transaction(
    conn: asyncpg.Connection, *, transaction_id: UUID, user_id: UUID
) -> dict | None:
    """ab-342 Undo: the user's soft-deleted manual row, locked."""
    row = await conn.fetchrow(
        """
        SELECT t.id
        FROM transactions_all t
        JOIN accounts a ON a.id = t.account_id
        WHERE t.id = $1 AND a.user_id = $2 AND t.import_id IS NULL AND t.deleted_at IS NOT NULL
        FOR UPDATE OF t
        """,
        transaction_id,
        user_id,
    )
    return dict(row) if row else None


async def restore_transaction(conn: asyncpg.Connection, *, transaction_id: UUID) -> None:
    await conn.execute("UPDATE transactions_all SET deleted_at = NULL WHERE id = $1", transaction_id)
