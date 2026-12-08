from datetime import date
from uuid import UUID

import asyncpg

from app.services.statement_files import file_type_of


# ab-168: how far a statement's lines are allocated. A statement covers
# every live line on its account dated in its period (rows an earlier
# overlapping upload recorded and manual entries too - closing locks the
# dates); without a period, the rows this upload added. A line is fully
# allocated once its allocations cover its amount - "No allocation" rows
# (an allocation with no category) and rows handled at import included.
# Only for a parsed upload; null otherwise. Needs statement_imports si and
# accounts a.
ALLOCATION_PROGRESS_COLUMNS = """
            CASE WHEN si.status = 'parsed' THEN prog.lines_count END AS lines_count,
            CASE WHEN si.status = 'parsed' THEN prog.fully_allocated_count END AS fully_allocated_count,
            CASE WHEN si.status = 'parsed' THEN prog.partly_allocated_count END AS partly_allocated_count,
            CASE WHEN si.status = 'parsed' THEN prog.not_allocated_count END AS not_allocated_count,
            CASE WHEN si.status = 'parsed' THEN prog.left_to_allocate END AS left_to_allocate,
            a.currency,
            cp.closed_at
"""
ALLOCATION_PROGRESS_JOINS = """
        LEFT JOIN LATERAL (
            SELECT COUNT(*) AS lines_count,
                   COUNT(*) FILTER (WHERE x.allocated >= x.amount) AS fully_allocated_count,
                   COUNT(*) FILTER (WHERE x.allocated > 0 AND x.allocated < x.amount) AS partly_allocated_count,
                   COUNT(*) FILTER (WHERE x.allocated = 0 AND x.amount > 0) AS not_allocated_count,
                   COALESCE(SUM(GREATEST(x.amount - x.allocated, 0)), 0) AS left_to_allocate
            FROM (
                SELECT t.amount, COALESCE((SELECT SUM(al.original_amount) FROM allocations al
                                           WHERE al.transaction_id = t.id), 0) AS allocated
                FROM transactions t
                WHERE si.status = 'parsed' AND si.period_start IS NOT NULL AND si.period_end IS NOT NULL
                  AND t.account_id = si.account_id AND t.txn_date BETWEEN si.period_start AND si.period_end
                UNION ALL
                SELECT t.amount, COALESCE((SELECT SUM(al.original_amount) FROM allocations al
                                           WHERE al.transaction_id = t.id), 0)
                FROM transactions t
                WHERE si.status = 'parsed' AND (si.period_start IS NULL OR si.period_end IS NULL)
                  AND t.import_id = si.id
            ) x
        ) prog ON true
        LEFT JOIN closed_periods cp ON cp.statement_import_id = si.id AND cp.reopened_at IS NULL
"""


_ITEM_SELECT = f"""
        SELECT
            si.id, si.account_id, a.nickname AS account_nickname, si.file_name,
            si.status, si.period_start, si.period_end, si.row_count,
            si.error_detail, si.created_at, si.reviewed_at, si.allocated_at,
            -- ab-297: rows this upload created; 0 from a parsed statement
            -- means every row was already recorded by an earlier upload.
            CASE WHEN si.status = 'parsed'
                 THEN (SELECT COUNT(*) FROM transactions t WHERE t.import_id = si.id) END AS added_count,
            -- ab-334: of those, rows with an allocation (the delete
            -- confirmation says so).
            CASE WHEN si.status = 'parsed'
                 THEN (SELECT COUNT(*) FROM transactions t WHERE t.import_id = si.id
                       AND EXISTS (SELECT 1 FROM allocations al WHERE al.transaction_id = t.id)) END AS allocated_count,
            p.step AS progress_step, p.reviewed_count AS progress_reviewed_count,
            p.total_count AS progress_total_count, p.updated_at AS progress_updated_at,
            {ALLOCATION_PROGRESS_COLUMNS}
        FROM statement_imports si
        JOIN accounts a ON a.id = si.account_id
        LEFT JOIN statement_import_progress p ON p.import_id = si.id
        {ALLOCATION_PROGRESS_JOINS}
"""


async def list_statement_imports(
    pool: asyncpg.Pool,
    *,
    user_id: UUID,
    page: int,
    page_size: int,
    search: str | None,
    status: str | None,
    account_id: UUID | None,
    sort_dir: str,
) -> tuple[list[dict], int]:
    # Joined through accounts.user_id - never scoped to statement_imports
    # directly, so a user can never see another user's imports even if
    # they guess an import id or account id.
    where = """
        WHERE a.user_id = $1
          AND ($2::text IS NULL OR si.file_name ILIKE '%' || $2 || '%')
          AND ($3::text IS NULL OR si.status = $3)
          AND ($4::uuid IS NULL OR si.account_id = $4)
    """
    params = [user_id, search, status, account_id]

    # The count skips the per-row figures.
    count_row = await pool.fetchrow(
        f"SELECT COUNT(*) AS total FROM statement_imports si JOIN accounts a ON a.id = si.account_id {where}",
        *params,
    )
    total = count_row["total"]

    order_direction = "ASC" if sort_dir == "asc" else "DESC"
    paged_query = f"""
        {_ITEM_SELECT}
        {where}
        ORDER BY si.created_at {order_direction}
        LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}
    """
    rows = await pool.fetch(paged_query, *params, page_size, (page - 1) * page_size)

    return [dict(row) for row in rows], total


async def get_import_item(
    conn: asyncpg.Pool | asyncpg.Connection, *, import_id: UUID, user_id: UUID
) -> dict | None:
    """One upload as the uploads list shows it (ab-169 close / reopen)."""
    row = await conn.fetchrow(f"{_ITEM_SELECT} WHERE si.id = $1 AND a.user_id = $2", import_id, user_id)
    return dict(row) if row else None


async def get_import_owned_by_user(pool: asyncpg.Pool, *, import_id: UUID, user_id: UUID) -> dict | None:
    """Confirms an import_id both exists and belongs to this user, for
    ab-51's List-transactions API to 404 on a guessed/foreign import_id
    the same way it already does for account_id (via get_account).
    """
    row = await pool.fetchrow(
        """
        SELECT si.id
        FROM statement_imports si
        JOIN accounts a ON a.id = si.account_id
        WHERE si.id = $1 AND a.user_id = $2
        """,
        import_id,
        user_id,
    )
    return dict(row) if row else None


# Cash accounts use a provider name and type. A dedicated debt ledger takes
# its lender from the owner's loan. Free-text lenders resolve only when a
# single active directory entry matches, including entries added after upload.
_IMPORT_PROVIDER_JOINS = r"""
    LEFT JOIN loans l ON l.ledger_account_id = a.id AND l.user_id = a.user_id
    LEFT JOIN institutions i ON (l.id IS NULL AND i.name = a.provider AND i.type = a.account_type)
        OR i.id = COALESCE(l.institution_id, (
            SELECT (array_agg(candidate.id))[1]
            FROM institutions candidate
            WHERE l.lender_other IS NOT NULL AND candidate.retired_at IS NULL
              AND lower(regexp_replace(candidate.name, '\s', '', 'g'))
                  = lower(regexp_replace(l.lender_other, '\s', '', 'g'))
            HAVING count(*) = 1
        ))
"""
_IMPORT_PROVIDER = "COALESCE(i.name, l.lender_other, a.provider) AS provider"
_IS_LOAN_LEDGER = "a.account_type IN ('loan', 'overdraft') AS is_loan_ledger"


async def get_import_for_processing(pool: asyncpg.Pool, *, import_id: UUID) -> dict | None:
    row = await pool.fetchrow(
        f"""
        SELECT si.id, si.account_id, si.storage_key, si.file_name, si.status, si.fingerprint,
               si.profile_id, {_IMPORT_PROVIDER}, {_IS_LOAN_LEDGER}, a.currency, a.user_id, i.id AS institution_id
        FROM statement_imports si
        JOIN accounts a ON a.id = si.account_id
        {_IMPORT_PROVIDER_JOINS}
        WHERE si.id = $1
        """,
        import_id,
    )
    return dict(row) if row else None


async def set_import_fingerprint(pool: asyncpg.Pool, *, import_id: UUID, fingerprint: str) -> None:
    """ab-312: the upload's page-1 layout shape (never its values), kept so
    an upload no profile could read can be re-matched once one exists."""
    await pool.execute("UPDATE statement_imports SET fingerprint = $1 WHERE id = $2", fingerprint, import_id)


async def get_import_sub_ledgers(pool: asyncpg.Pool, *, import_id: UUID) -> list[dict]:
    """The sub-ledgers the uploader selected for this import (ab-119) -
    empty for every import against an account with no sub-ledgers.
    """
    rows = await pool.fetch(
        """
        SELECT sl.id, sl.name
        FROM statement_import_sub_ledgers sis
        JOIN sub_ledgers sl ON sl.id = sis.sub_ledger_id
        WHERE sis.import_id = $1
        """,
        import_id,
    )
    return [dict(row) for row in rows]


async def get_untracked_loan_sections(pool: asyncpg.Pool, *, import_id: UUID, user_id: UUID) -> list[dict]:
    # A parsed multi-section import succeeded only if every selected section was found.
    # Dedupe can leave rows on an earlier upload. Only prefill when this upload
    # owns its complete set of rows and its last day has an unambiguous balance.
    rows = await pool.fetch(
        """
        SELECT sl.id AS sub_ledger_id, sl.name, a.provider AS lender, a.currency,
               latest.balance, latest.txn_date AS balance_date
        FROM statement_imports si
        JOIN accounts a ON a.id = si.account_id
        JOIN statement_import_sub_ledgers sis ON sis.import_id = si.id
        JOIN sub_ledgers sl ON sl.id = sis.sub_ledger_id AND sl.account_id = a.id
        LEFT JOIN LATERAL (
            SELECT t.txn_date, CASE WHEN count(t.balance_after) = count(*)
                                    AND min(t.balance_after) = max(t.balance_after)
                                    THEN min(t.balance_after) END AS balance
            FROM transactions t
            WHERE t.account_id = a.id AND t.sub_ledger_id = sl.id AND t.source = 'statement'
              AND t.currency = a.currency AND t.import_id = si.id
            GROUP BY t.txn_date ORDER BY t.txn_date DESC LIMIT 1
        ) latest ON si.row_count = (SELECT count(*) FROM transactions t WHERE t.import_id = si.id)
        WHERE si.id = $1 AND a.user_id = $2 AND si.status = 'parsed' AND a.is_active
          AND a.account_type NOT IN ('loan', 'overdraft') AND sl.role = 'loan'
          AND NOT EXISTS (SELECT 1 FROM loans l WHERE l.linked_sub_ledger_id = sl.id
                          AND l.user_id = a.user_id AND l.kind = 'loan')
        ORDER BY sl.name, sl.id
        """,
        import_id, user_id,
    )
    return [dict(row) for row in rows]


async def add_import_sub_ledgers(pool: asyncpg.Pool, *, import_id: UUID, sub_ledger_ids: list[UUID]) -> None:
    if not sub_ledger_ids:
        return
    await pool.executemany(
        "INSERT INTO statement_import_sub_ledgers (import_id, sub_ledger_id) VALUES ($1, $2)",
        [(import_id, sub_ledger_id) for sub_ledger_id in sub_ledger_ids],
    )


# ab-297/ab-301: the rows an upload's review lists (its own, plus statement
# rows on the account in its period - see get_import_rows) and the earlier
# upload holding most of them. Shared by the progress endpoint's
# already_recorded_by and by removing a duplicate, so the two never drift.
_OVERLAP_CTES = """
        si AS (SELECT * FROM statement_imports WHERE id = $1),
        covered AS (
            SELECT t.import_id
            FROM transactions t, si
            WHERE t.import_id = $1
               OR (
                    t.account_id = si.account_id
                AND t.source = 'statement'
                AND si.period_start IS NOT NULL AND si.period_end IS NOT NULL
                AND t.txn_date BETWEEN si.period_start AND si.period_end
                AND (
                    NOT EXISTS (SELECT 1 FROM statement_import_sub_ledgers s WHERE s.import_id = $1)
                    OR t.sub_ledger_id IN (SELECT s.sub_ledger_id FROM statement_import_sub_ledgers s WHERE s.import_id = $1)
                )
               )
        ),
        earlier AS (
            SELECT import_id FROM covered
            WHERE import_id IS NOT NULL AND import_id <> $1
            GROUP BY import_id
            ORDER BY COUNT(*) DESC, import_id
            LIMIT 1
        )"""


async def get_import_overlap(pool: asyncpg.Pool, *, import_id: UUID) -> dict:
    """ab-297: of the rows an upload's review lists, how many it added and
    how many an earlier upload had already recorded, and the earlier upload
    holding most of them. Callers check ownership first."""
    row = await pool.fetchrow(
        f"""
        WITH {_OVERLAP_CTES}
        SELECT
            (SELECT COUNT(*) FROM covered WHERE import_id = $1) AS added_count,
            (SELECT COUNT(*) FROM covered WHERE import_id IS DISTINCT FROM $1) AS already_count,
            e.id AS earlier_id, e.file_name AS earlier_file_name, e.created_at AS earlier_uploaded_at
        FROM (SELECT 1) one
        LEFT JOIN earlier ON true
        LEFT JOIN statement_imports e ON e.id = earlier.import_id
        """,
        import_id,
    )
    earlier = None
    if row["earlier_id"] is not None:
        earlier = {"import_id": row["earlier_id"], "file_name": row["earlier_file_name"],
                   "uploaded_at": row["earlier_uploaded_at"]}
    return {"added_count": row["added_count"], "already_count": row["already_count"], "earlier": earlier}


async def move_applies_to_earlier(conn: asyncpg.Connection, *, import_id: UUID) -> int:
    """ab-301: points a duplicate upload's allocation batches at the earlier
    upload, so their batch Undo shows in that upload's review. Each batch
    goes to the upload holding most of the rows it filed (same account,
    oldest upload on a tie); a batch with no rows left goes to the upload
    already_recorded_by names. With no earlier upload a batch is left
    alone, and the delete's ON DELETE SET NULL applies as before. Undone
    batches move too, keeping the history together. Returns how many moved."""
    status = await conn.execute(
        f"""
        WITH {_OVERLAP_CTES},
        by_rows AS (
            SELECT DISTINCT ON (al.apply_id) al.apply_id, t.import_id
            FROM category_applies ca
            JOIN allocations al ON al.apply_id = ca.id
            JOIN transactions t ON t.id = al.transaction_id
            JOIN statement_imports e ON e.id = t.import_id
            JOIN si ON e.account_id = si.account_id
            WHERE ca.import_id = $1 AND t.import_id <> $1
            GROUP BY al.apply_id, t.import_id, e.created_at
            ORDER BY al.apply_id, COUNT(*) DESC, e.created_at, t.import_id
        ),
        targets AS (
            SELECT ca.id, COALESCE(b.import_id, (SELECT import_id FROM earlier)) AS import_id
            FROM category_applies ca
            LEFT JOIN by_rows b ON b.apply_id = ca.id
            WHERE ca.import_id = $1
        )
        UPDATE category_applies ca
        SET import_id = tg.import_id
        FROM targets tg
        WHERE ca.id = tg.id AND tg.import_id IS NOT NULL
        """,
        import_id,
    )
    return int(status.split()[-1])


class ImportStillProcessing(Exception):
    """The upload is still being read; it can't be deleted yet."""


async def soft_delete_import(pool: asyncpg.Pool, *, import_id: UUID) -> int | None:
    """ab-334: deletes an upload - a soft delete of the upload and of every
    transaction it added, in one transaction. `transactions` and
    `statement_imports` are views over live rows (beyondSavingdb 000041),
    so the deleted records drop out of every query; nothing is removed.
    Callers check ownership. Returns how many transactions were deleted,
    or None when the upload is already gone. Raises ImportStillProcessing
    while it is being read.

    ab-301: its allocation batches first move to an earlier upload holding
    their rows (see move_applies_to_earlier). A live transfer paired with
    one of its rows is unpaired, so it can be paired again."""
    async with pool.acquire() as conn, conn.transaction():
        status = await conn.fetchval(
            "SELECT status FROM statement_imports WHERE id = $1 FOR UPDATE",
            import_id,
        )
        if status is None:
            return None
        if status == "pending":
            raise ImportStillProcessing()
        await move_applies_to_earlier(conn, import_id=import_id)
        await conn.execute(
            """
            UPDATE transactions o SET transfer_group_id = NULL
            WHERE o.transfer_group_id IN (SELECT transfer_group_id FROM transactions WHERE import_id = $1
                                          AND transfer_group_id IS NOT NULL)
              AND o.import_id IS DISTINCT FROM $1
            """,
            import_id,
        )
        removed = await conn.execute(
            "UPDATE transactions SET deleted_at = now() WHERE import_id = $1",
            import_id,
        )
        await conn.execute(
            "UPDATE statement_imports SET deleted_at = now() WHERE id = $1",
            import_id,
        )
        return int(removed.split()[-1])


async def accept_handled_rows(
    pool: asyncpg.Pool, *, transaction_ids: list[UUID],
    loan_presets: dict[UUID, dict] | None = None, user_id: UUID | None = None,
) -> int:
    """ab-335: accepts rows handled at import. Callers pass only the
    upload's own handled rows (checked against its review)."""
    if loan_presets:
        return await pool.fetchval(
            """
            WITH presets AS (
                SELECT * FROM unnest($2::uuid[], $3::uuid[], $4::text[]) AS p(transaction_id, loan_id, loan_role)
            ), accepted AS (
                UPDATE transactions SET handling_accepted_at = now()
                WHERE id = ANY($1::uuid[]) AND handled_as IS NOT NULL AND handling_accepted_at IS NULL
                RETURNING id, handled_as, direction, currency, account_id, sub_ledger_id
            ), linked AS (
                UPDATE allocations al SET loan_id = p.loan_id, loan_role = p.loan_role
                FROM accepted t
                JOIN presets p ON p.transaction_id = t.id
                JOIN loans l ON l.id = p.loan_id AND l.user_id = $5 AND l.status = 'active' AND l.currency = t.currency
                WHERE al.transaction_id = t.id AND t.handled_as = 'loan' AND al.loan_id IS NULL
                  AND (SELECT count(*) FROM allocations a WHERE a.transaction_id = t.id) = 1
                  AND (
                    (p.loan_role = 'repayment' AND l.kind = 'loan' AND t.direction = 'out'
                      AND EXISTS (SELECT 1 FROM categories c WHERE c.id = al.category_id AND c.user_id = $5
                                  AND (c.entry_type = 'loan_repayment'
                                       OR (c.is_default AND c.name = 'Loan Repayment' AND c.type = 'expense'))))
                    OR (p.loan_role IN ('payout', 'overdraft_repayment') AND l.kind = 'overdraft'
                        AND t.direction = CASE WHEN p.loan_role = 'payout' THEN 'in' ELSE 'out' END
                        AND al.category_id IS NULL AND l.linked_account_id = t.account_id
                        AND l.linked_sub_ledger_id IS NOT DISTINCT FROM t.sub_ledger_id)
                  )
                RETURNING al.id
            )
            SELECT count(*) FROM accepted
            """,
            transaction_ids, list(loan_presets), [p["loan_id"] for p in loan_presets.values()],
            [p["loan_role"] for p in loan_presets.values()], user_id,
        )
    status = await pool.execute(
        """
        UPDATE transactions SET handling_accepted_at = now()
        WHERE id = ANY($1::uuid[]) AND handled_as IS NOT NULL AND handling_accepted_at IS NULL
        """,
        transaction_ids,
    )
    return int(status.split()[-1])


async def set_import_allocated(pool: asyncpg.Pool, *, import_id: UUID, allocated: bool):
    """ab-296: the user moved on from Allocation to Review (or back).
    Callers check the import is the user's first."""
    return await pool.fetchval(
        "UPDATE statement_imports SET allocated_at = CASE WHEN $2 THEN now() END WHERE id = $1 RETURNING allocated_at",
        import_id,
        allocated,
    )


async def mark_import_failed(pool: asyncpg.Pool, *, import_id: UUID, error_detail: str) -> None:
    await pool.execute(
        "UPDATE statement_imports SET status = 'failed', error_detail = $1 WHERE id = $2",
        error_detail,
        import_id,
    )


async def mark_import_parsed(
    pool: asyncpg.Pool,
    *,
    import_id: UUID,
    period_start: date | None,
    period_end: date | None,
    row_count: int,
    opening_balance: float | None = None,
    opening_balance_date: date | None = None,
    profile_id: UUID | None = None,
    loan_closing_balance: float | None = None,
) -> None:
    """profile_id: the statement profile that read the file (ab-312);
    None when a bespoke parser read it."""
    await pool.execute(
        """
        UPDATE statement_imports
        SET status = 'parsed', period_start = $1, period_end = $2, row_count = $3,
            opening_balance = $4, opening_balance_date = $5, profile_id = $7, loan_closing_balance = $8
        WHERE id = $6
        """,
        period_start,
        period_end,
        row_count,
        opening_balance,
        opening_balance_date,
        import_id,
        profile_id,
        loan_closing_balance,
    )


async def set_sub_ledger_opening_balances(
    pool: asyncpg.Pool, *, import_id: UUID, opening_balances: list[tuple[UUID, float, date]]
) -> None:
    """Records each selected sub-ledger's own opening balance (book
    balance's BBF anchor) against the statement_import_sub_ledgers row
    add_import_sub_ledgers already inserted for this import - one entry
    per (sub_ledger_id, opening_balance, opening_balance_date) tuple.
    """
    if not opening_balances:
        return
    await pool.executemany(
        """
        UPDATE statement_import_sub_ledgers
        SET opening_balance = $1, opening_balance_date = $2
        WHERE import_id = $3 AND sub_ledger_id = $4
        """,
        [
            (opening_balance, opening_balance_date, import_id, sub_ledger_id)
            for sub_ledger_id, opening_balance, opening_balance_date in opening_balances
        ],
    )


async def create_statement_import(
    pool: asyncpg.Pool,
    *,
    import_id: UUID,
    account_id: UUID,
    file_name: str,
    storage_key: str,
) -> dict:
    row = await pool.fetchrow(
        """
        INSERT INTO statement_imports (id, account_id, file_name, storage_key)
        VALUES ($1, $2, $3, $4)
        RETURNING id, account_id, file_name, status, period_start, period_end,
                  row_count, error_detail, storage_key, created_at
        """,
        import_id,
        account_id,
        file_name,
        storage_key,
    )
    return dict(row)


# --- ab-315: the mapping wizard ---------------------------------------------------


async def set_import_status(pool, *, import_id: UUID, status: str) -> None:
    """needs_mapping / awaiting_support / pending - a state change that
    carries no failure message."""
    await pool.execute(
        "UPDATE statement_imports SET status = $1, error_detail = NULL WHERE id = $2", status, import_id
    )


async def wait_for_lender_layout(pool, *, import_id: UUID, profile_id: UUID | None) -> bool:
    """Only the first pending job can hand this file to support. A stale
    job cannot overwrite a subsequent successful read or layout choice."""
    result = await pool.fetchval(
        """
        UPDATE statement_imports SET status = 'awaiting_support', error_detail = NULL
        WHERE id = $1 AND status = 'pending' AND profile_id IS NOT DISTINCT FROM $2
        RETURNING id
        """, import_id, profile_id,
    )
    return result is not None


async def get_import_for_layout(pool, *, import_id: UUID, user_id: UUID) -> dict | None:
    """The uploader's own import, with what the wizard needs."""
    row = await pool.fetchrow(
        f"""
        SELECT si.id, si.status, si.storage_key, si.file_name, si.fingerprint,
               {_IMPORT_PROVIDER}, {_IS_LOAN_LEDGER}, a.currency, i.id AS institution_id
        FROM statement_imports si
        JOIN accounts a ON a.id = si.account_id
        {_IMPORT_PROVIDER_JOINS}
        WHERE si.id = $1 AND a.user_id = $2
        """,
        import_id,
        user_id,
    )
    return dict(row) if row else None


async def get_waiting_import(pool, *, import_id: UUID) -> dict | None:
    """ab-317: an upload waiting for support, for an admin to map - any
    user's, but only while it waits, and nothing about who uploaded it."""
    row = await pool.fetchrow(
        f"""
        SELECT si.id, si.status, si.storage_key, si.file_name, si.fingerprint,
               {_IMPORT_PROVIDER}, {_IS_LOAN_LEDGER}, a.currency, i.id AS institution_id
        FROM statement_imports si
        JOIN accounts a ON a.id = si.account_id
        {_IMPORT_PROVIDER_JOINS}
        WHERE si.id = $1 AND si.status = 'awaiting_support'
        """,
        import_id,
    )
    return dict(row) if row else None


async def list_awaiting_support(pool, *, limit: int, offset: int) -> tuple[list[dict], int]:
    """ab-317: the admin queue, newest first. The file name is used only to
    tell the file type; it never leaves this function."""
    rows = await pool.fetch(
        f"""
        SELECT si.id, si.created_at AS uploaded_at, si.file_name, si.fingerprint,
               {_IMPORT_PROVIDER}, i.id AS institution_id, i.name AS institution_name,
               count(*) OVER () AS total
        FROM statement_imports si
        JOIN accounts a ON a.id = si.account_id
        {_IMPORT_PROVIDER_JOINS}
        WHERE si.status = 'awaiting_support'
        ORDER BY si.created_at DESC, si.id
        LIMIT $1 OFFSET $2
        """,
        limit,
        offset,
    )
    total = rows[0]["total"] if rows else await pool.fetchval(
        "SELECT count(*) FROM statement_imports WHERE status = 'awaiting_support'"
    )
    items = []
    for r in rows:
        item = {k: r[k] for k in ("id", "uploaded_at", "fingerprint", "provider", "institution_id", "institution_name")}
        item["file_type"] = file_type_of(r["file_name"] or "") or "pdf"
        items.append(item)
    return items, int(total)


async def list_waiting_imports(pool, *, institution_id: UUID, is_loan_ledger: bool) -> list[UUID]:
    """Uploads of this institution waiting for support - to re-read once a
    layout for it becomes active."""
    rows = await pool.fetch(
        f"""
        SELECT si.id
        FROM statement_imports si
        JOIN accounts a ON a.id = si.account_id
        {_IMPORT_PROVIDER_JOINS}
        WHERE si.status = 'awaiting_support' AND i.id = $1
          AND (a.account_type IN ('loan', 'overdraft')) = $2
        ORDER BY si.created_at
        """,
        institution_id,
        is_loan_ledger,
    )
    return [r["id"] for r in rows]


async def queue_with_layout(pool, *, import_id: UUID, profile_id: UUID, fingerprint: str | None) -> None:
    """The uploader saved a layout for this upload: it is read next with that
    exact layout (profile_id), and its fingerprint is the one the layout was
    saved under, taken from the file by the current code."""
    await pool.execute(
        """
        UPDATE statement_imports
        SET status = 'pending', error_detail = NULL, profile_id = $2,
            fingerprint = COALESCE($3, fingerprint)
        WHERE id = $1
        """,
        import_id,
        profile_id,
        fingerprint,
    )


async def return_to_mapping(pool, *, import_id: UUID, error_detail: str) -> None:
    """The saved layout didn't read the whole file: back to Columns, saying why."""
    await pool.execute(
        """
        UPDATE statement_imports
        SET status = 'needs_mapping', error_detail = $2, profile_id = NULL
        WHERE id = $1
        """,
        import_id,
        error_detail,
    )
