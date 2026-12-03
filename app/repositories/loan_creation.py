from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg

from app.services.limits import ACCOUNTS_MAX, enforce_limit


class LoanSourceNotFound(Exception):
    """An unavailable lender or linked account, including one owned by another user."""


class CurrencyMismatch(Exception):
    """Linked debt and the account it is read from must use the same currency."""


async def create_loan(
    pool: asyncpg.Pool, *, user_id: UUID, kind: str, name: str, institution_id: UUID | None,
    lender_other: str | None, currency: str | None, amount: Decimal, interest_rate: Decimal | None,
    interest_method: str | None, instalment: Decimal | None, repayment_frequency: str | None,
    repayment_day_of_month: int | None, repayment_weekday: int | None, repayment_date: date | None,
    starts_on: date | None, ends_on: date | None, linked_account_id: UUID | None, linked_sub_ledger_id: UUID | None,
) -> dict:
    async with pool.acquire() as conn, conn.transaction():
        provider = lender_other
        if institution_id is not None:
            provider = await conn.fetchval(
                "SELECT name FROM institutions WHERE id = $1 AND retired_at IS NULL FOR SHARE",
                institution_id,
            )
            if provider is None:
                raise LoanSourceNotFound("Lender not found.")

        ledger_id = None
        if linked_account_id or linked_sub_ledger_id:
            account = await conn.fetchrow(
                """
                SELECT a.id, a.currency FROM accounts a
                WHERE a.user_id = $1 AND a.is_active AND a.account_type NOT IN ('loan', 'overdraft')
                  AND ($2::uuid IS NULL OR a.id = $2)
                  AND ($3::uuid IS NULL OR EXISTS (
                      SELECT 1 FROM sub_ledgers s WHERE s.account_id = a.id AND s.id = $3 FOR SHARE
                  ))
                FOR SHARE OF a
                """,
                user_id, linked_account_id, linked_sub_ledger_id,
            )
            if account is None:
                raise LoanSourceNotFound("Linked account or sub-ledger not found.")
            if currency is not None and currency != account["currency"]:
                raise CurrencyMismatch()
            currency = account["currency"]
            linked_account_id = account["id"]
        else:
            currency = currency or "KES"
            # Two concurrent loan creations must not claim the same remaining account slot.
            await conn.execute("SELECT id FROM users WHERE id = $1 FOR NO KEY UPDATE", user_id)
            await enforce_limit(conn, user_id, ACCOUNTS_MAX)
            # Internal ledgers need a distinct number, even for two loans from the same lender.
            ledger_id = await conn.fetchval(
                """
                INSERT INTO accounts (user_id, nickname, account_type, provider, account_number, currency)
                VALUES ($1, $2, $3, $4, $5, $6) RETURNING id
                """,
                user_id, name, kind, provider, str(uuid4()), currency,
            )
        row = await conn.fetchrow(
            """
            INSERT INTO loans_all (
                user_id, kind, name, institution_id, lender_other, currency, amount,
                interest_rate, interest_method, instalment, repayment_frequency,
                repayment_day_of_month, repayment_weekday, repayment_date, starts_on, ends_on,
                ledger_account_id, linked_account_id, linked_sub_ledger_id
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19
            )
            RETURNING id, kind, name, institution_id, lender_other, currency, amount,
                interest_rate, interest_method, instalment, repayment_frequency,
                repayment_day_of_month, repayment_weekday, repayment_date, starts_on, ends_on,
                ledger_account_id, linked_account_id, linked_sub_ledger_id, status
            """,
            user_id, kind, name, institution_id, lender_other, currency, amount,
            interest_rate, interest_method, instalment, repayment_frequency,
            repayment_day_of_month, repayment_weekday, repayment_date, starts_on, ends_on,
            ledger_id, linked_account_id, linked_sub_ledger_id,
        )
        return dict(row)
