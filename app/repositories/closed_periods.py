"""Closed periods (ab-166 / ab-169).

A statement's period - its account's dates period_start..period_end - can
be closed once every line dated in it is allocated. A live close is a row
with reopened_at IS NULL; reopening keeps the row (beyondSavingdb 000047).
While a period is closed nothing dated in it may change.
"""

from datetime import date
from uuid import UUID

import asyncpg


def closed_import_sql(t: str = "t") -> str:
    """The statement whose live close covers transaction {t}'s date on its
    account (NULL when none) - for a SELECT list."""
    return (
        "(SELECT cp.statement_import_id FROM closed_periods cp"
        f" WHERE cp.account_id = {t}.account_id AND cp.reopened_at IS NULL"
        f" AND {t}.txn_date BETWEEN cp.period_start AND cp.period_end"
        " ORDER BY cp.closed_at LIMIT 1)"
    )


def in_open_period_sql(t: str = "t") -> str:
    """True when transaction {t}'s date is in no closed period - for a WHERE."""
    return (
        "NOT EXISTS (SELECT 1 FROM closed_periods cp"
        f" WHERE cp.account_id = {t}.account_id AND cp.reopened_at IS NULL"
        f" AND {t}.txn_date BETWEEN cp.period_start AND cp.period_end)"
    )


async def closed_transaction_ids(
    conn: asyncpg.Pool | asyncpg.Connection, *, transaction_ids: list[UUID]
) -> set[UUID]:
    """Of these transactions (live or soft-deleted), the ones dated in a
    closed period of their account."""
    if not transaction_ids:
        return set()
    rows = await conn.fetch(
        f"""
        SELECT t.id FROM transactions_all t
        WHERE t.id = ANY($1::uuid[]) AND NOT {in_open_period_sql("t")}
        """,
        transaction_ids,
    )
    return {row["id"] for row in rows}


async def closed_dates(
    conn: asyncpg.Pool | asyncpg.Connection, *, account_id: UUID, dates: list[date]
) -> set[date]:
    """Of these dates, the ones in a closed period of the account."""
    if not dates:
        return set()
    rows = await conn.fetch(
        """
        SELECT DISTINCT d FROM unnest($2::date[]) AS d
        WHERE EXISTS (SELECT 1 FROM closed_periods cp
                      WHERE cp.account_id = $1 AND cp.reopened_at IS NULL
                        AND d BETWEEN cp.period_start AND cp.period_end)
        """,
        account_id,
        dates,
    )
    return {row["d"] for row in rows}


async def import_has_closed_rows(conn: asyncpg.Pool | asyncpg.Connection, *, import_id: UUID) -> bool:
    """Whether any live row this upload added is dated in a closed period."""
    return bool(
        await conn.fetchval(
            f"""
            SELECT EXISTS (SELECT 1 FROM transactions t
                           WHERE t.import_id = $1 AND NOT {in_open_period_sql("t")})
            """,
            import_id,
        )
    )


async def close_period(
    conn: asyncpg.Connection, *, statement_import: dict, user_id: UUID
) -> dict | None:
    """Closes the statement's period. None when it is already closed (the
    one-live-close-per-statement index)."""
    return await conn.fetchrow(
        """
        INSERT INTO closed_periods (statement_import_id, account_id, period_start, period_end, closed_by)
        VALUES ($1, $2, $3, $4, $5)
        ON CONFLICT (statement_import_id) WHERE reopened_at IS NULL DO NOTHING
        RETURNING closed_at
        """,
        statement_import["id"],
        statement_import["account_id"],
        statement_import["period_start"],
        statement_import["period_end"],
        user_id,
    )


async def reopen_period(conn: asyncpg.Pool | asyncpg.Connection, *, import_id: UUID, user_id: UUID) -> bool:
    """Reopens the statement's live close. False when it isn't closed."""
    status = await conn.execute(
        """
        UPDATE closed_periods SET reopened_at = now(), reopened_by = $2
        WHERE statement_import_id = $1 AND reopened_at IS NULL
        """,
        import_id,
        user_id,
    )
    return status.split()[-1] != "0"
