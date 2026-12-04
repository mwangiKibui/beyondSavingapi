from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg

from app.services.limits import ACCOUNTS_MAX, enforce_limit


class LoanSourceNotFound(Exception):
    """An unavailable lender or linked account, including one owned by another user."""


class LoanSectionAlreadyTracked(Exception):
    """The section is already attached to a tracked loan."""


class FulizaAlreadyTracked(Exception):
    """An M-Pesa account can have only one active facility for automatic matching."""


class FulizaAccountMismatch(Exception):
    """Fuliza activity is available through its linked M-Pesa account."""


FULIZA_PROVIDERS = ("fuliza", "fuliza m-pesa", "fuliza mpesa")


class CurrencyMismatch(Exception):
    """Linked debt and the account it is read from must use the same currency."""


LOAN_COLUMNS = """
    id, kind, name, institution_id, lender_other, currency, amount, total_to_repay, interest_rate, interest_method,
    instalment, repayment_frequency, repayment_day_of_month, repayment_weekday, repayment_date,
    starts_on, ends_on, tracking_mode, opening_balance, opening_balance_date, next_payment_on, payments_remaining,
    ledger_account_id, linked_account_id, linked_sub_ledger_id, status
"""


async def _active_lender(conn: asyncpg.Connection, institution_id: UUID) -> str:
    name = await conn.fetchval(
        "SELECT name FROM institutions WHERE id = $1 AND retired_at IS NULL FOR SHARE", institution_id,
    )
    if name is None:
        raise LoanSourceNotFound("Lender not found.")
    return name


async def _check_active_fuliza(conn, account: asyncpg.Record, loan_id: UUID | None = None) -> None:
    # The caller holds the account's row lock. This subsequent query sees
    # earlier committed creations and reactivations under READ COMMITTED.
    if account["account_type"] != "mobile_money" or (account["provider"] or "").strip().lower() not in ("m-pesa", "mpesa"):
        raise FulizaAccountMismatch()
    duplicate = await conn.fetchval(
        """SELECT EXISTS (
            SELECT 1 FROM loans l LEFT JOIN institutions i ON i.id = l.institution_id
            WHERE l.linked_account_id = $1 AND l.kind = 'overdraft' AND l.status = 'active'
              AND l.id IS DISTINCT FROM $2::uuid
              AND lower(trim(COALESCE(i.name, l.lender_other))) = ANY($3::text[])
        )""", account["id"], loan_id, FULIZA_PROVIDERS,
    )
    if duplicate:
        raise FulizaAlreadyTracked()


def _ledger_nickname(name: str | None, lender: str, currency: str, amount: Decimal) -> str:
    return name or f"{lender} · {currency} {amount:,.2f}"


async def create_loan(
    pool: asyncpg.Pool, *, user_id: UUID, kind: str, name: str | None, institution_id: UUID | None,
    lender_other: str | None, currency: str | None, amount: Decimal | None, interest_rate: Decimal | None,
    interest_method: str | None, instalment: Decimal | None, repayment_frequency: str | None,
    repayment_day_of_month: int | None, repayment_weekday: int | None, repayment_date: date | None,
    starts_on: date | None, ends_on: date | None, linked_account_id: UUID | None, linked_sub_ledger_id: UUID | None,
    total_to_repay: Decimal | None = None,
    tracking_mode: str = "new", opening_balance: Decimal | None = None, opening_balance_date: date | None = None,
    next_payment_on: date | None = None, payments_remaining: int | None = None,
) -> dict:
    async with pool.acquire() as conn, conn.transaction():
        provider = lender_other
        if institution_id is not None:
            provider = await _active_lender(conn, institution_id)

        ledger_id = None
        if linked_account_id or linked_sub_ledger_id:
            account = await conn.fetchrow(
                """
                SELECT a.id, a.currency, a.account_type, a.provider FROM accounts a
                WHERE a.user_id = $1 AND a.is_active AND a.account_type NOT IN ('loan', 'overdraft')
                  AND ($2::uuid IS NULL OR a.id = $2)
                  AND ($3::uuid IS NULL OR EXISTS (
                      SELECT 1 FROM sub_ledgers s WHERE s.account_id = a.id AND s.id = $3 FOR SHARE
                  ))
                FOR NO KEY UPDATE OF a
                """,
                user_id, linked_account_id, linked_sub_ledger_id,
            )
            if account is None:
                raise LoanSourceNotFound("Linked account or sub-ledger not found.")
            if currency is not None and currency != account["currency"]:
                raise CurrencyMismatch()
            currency = account["currency"]
            linked_account_id = account["id"]
            # Holding the account lock serializes two tabs tracking the same section.
            if kind == "loan" and linked_sub_ledger_id and await conn.fetchval(
                """SELECT EXISTS (SELECT 1 FROM loans WHERE linked_sub_ledger_id = $1 AND kind = 'loan')""",
                linked_sub_ledger_id,
            ):
                raise LoanSectionAlreadyTracked()
            if kind == "overdraft" and provider.strip().lower() in FULIZA_PROVIDERS:
                await _check_active_fuliza(conn, account)
        else:
            currency = currency or "KES"
            # Two concurrent loan creations must not claim the same remaining account slot.
            await conn.execute("SELECT id FROM users WHERE id = $1 FOR NO KEY UPDATE", user_id)
            await enforce_limit(conn, user_id, ACCOUNTS_MAX)
            # Internal ledgers need a distinct number, even for two loans from the same lender.
            nickname = _ledger_nickname(name, provider, currency, amount or opening_balance)
            ledger_id = await conn.fetchval(
                """
                INSERT INTO accounts (user_id, nickname, account_type, provider, account_number, currency)
                VALUES ($1, $2, $3, $4, $5, $6) RETURNING id
                """,
                user_id, nickname, kind, provider, str(uuid4()), currency,
            )
        row = await conn.fetchrow(
            f"""
            INSERT INTO loans_all (
                user_id, kind, name, institution_id, lender_other, currency, amount,
                interest_rate, interest_method, instalment, repayment_frequency,
                repayment_day_of_month, repayment_weekday, repayment_date, starts_on, ends_on,
                total_to_repay, tracking_mode, opening_balance, opening_balance_date, next_payment_on, payments_remaining,
                ledger_account_id, linked_account_id, linked_sub_ledger_id
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16,
                $17, $18, $19, $20, $21, $22, $23, $24, $25
            )
            RETURNING {LOAN_COLUMNS}
            """,
            user_id, kind, name, institution_id, lender_other, currency, amount,
            interest_rate, interest_method, instalment, repayment_frequency,
            repayment_day_of_month, repayment_weekday, repayment_date, starts_on, ends_on,
            total_to_repay, tracking_mode, opening_balance, opening_balance_date, next_payment_on, payments_remaining,
            ledger_id, linked_account_id, linked_sub_ledger_id,
        )
        return dict(row)


async def get_loan_terms(conn, *, loan_id: UUID, user_id: UUID, lock: bool = False) -> dict | None:
    sql = f"SELECT {LOAN_COLUMNS} FROM loans WHERE id = $1 AND user_id = $2"
    if lock:
        sql += " FOR UPDATE"
    row = await conn.fetchrow(sql, loan_id, user_id)
    return dict(row) if row is not None else None


async def save_loan_terms(
    conn: asyncpg.Connection, *, loan_id: UUID, user_id: UUID, current: dict, changes: dict,
) -> None:
    # Field names here are keys of the validated UpdateLoanRequest. All values are bound parameters.
    provider = changes.get("lender_other")
    if changes.get("institution_id"):
        provider = await _active_lender(conn, changes["institution_id"])
    if (current["kind"] == "overdraft" and current["linked_account_id"]
            and changes.get("status", current["status"]) == "active"
            and {"status", "institution_id", "lender_other"} & changes.keys()):
        lender = provider or current["lender_other"]
        if not lender:
            lender = await conn.fetchval("SELECT name FROM institutions WHERE id = $1", current["institution_id"])
        if lender.strip().lower() in FULIZA_PROVIDERS:
            account = await conn.fetchrow(
                "SELECT id, account_type, provider FROM accounts WHERE id = $1 FOR NO KEY UPDATE",
                current["linked_account_id"],
            )
            if account is None:
                raise LoanSourceNotFound("Linked account not found.")
            await _check_active_fuliza(conn, account, loan_id)
    assignments = ", ".join(f"{field} = ${n}" for n, field in enumerate(changes, start=3))
    await conn.execute(
        f"UPDATE loans SET {assignments}, updated_at = now() WHERE id = $1 AND user_id = $2",
        loan_id, user_id, *changes.values(),
    )
    if not current["ledger_account_id"]:
        return
    name = changes.get("name", current["name"])
    fallback_amount_changed = name is None and ("amount" in changes or "opening_balance" in changes)
    if "name" in changes or provider is not None or fallback_amount_changed:
        lender = provider or current["lender_other"]
        if not name and lender is None:
            # Existing loans can still point to an institution retired since creation.
            lender = await conn.fetchval("SELECT name FROM institutions WHERE id = $1", current["institution_id"])
        amount = changes.get("amount", current["amount"]) or changes.get("opening_balance", current["opening_balance"])
        nickname = _ledger_nickname(name, lender, current["currency"], amount)
        await conn.execute(
            """UPDATE accounts SET nickname = $3, provider = COALESCE($4, provider), updated_at = now()
               WHERE id = $1 AND user_id = $2""",
            current["ledger_account_id"], user_id, nickname, provider,
        )
