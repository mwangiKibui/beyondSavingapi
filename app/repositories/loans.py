from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

import asyncpg

from app.repositories.loan_movements import LOAN_MOVEMENTS


def _month_date(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, monthrange(year, month)[1]))


def next_repayment_date(
    frequency: str | None, *, starts: date, today: date, ends: date | None = None,
    day: int | None = None, weekday: int | None = None, due: date | None = None,
) -> date | None:
    """First scheduled date on or after today, within the loan term."""
    target = max(starts, today)
    if ends and target > ends:
        return None
    if frequency == "daily":
        result = target
    elif frequency in ("weekly", "fortnightly") and weekday is not None:
        first = starts + timedelta(days=(weekday - starts.isoweekday()) % 7)
        interval = 14 if frequency == "fortnightly" else 7
        result = target + timedelta(days=(first - target).days % interval)
    elif frequency in ("monthly", "quarterly") and day is not None:
        interval = 3 if frequency == "quarterly" else 1
        start_month = starts.year * 12 + starts.month - 1
        target_month = target.year * 12 + target.month - 1
        month = target_month + (start_month - target_month) % interval
        result = _month_date(month // 12, month % 12 + 1, day)
        if result < target:
            month += interval
            result = _month_date(month // 12, month % 12 + 1, day)
    elif frequency == "yearly" and due is not None:
        result = _month_date(target.year, due.month, due.day)
        if result < target:
            result = _month_date(target.year + 1, due.month, due.day)
    elif frequency == "once" and due is not None and due >= target:
        result = due
    else:
        return None
    return result if ends is None or result <= ends else None


def final_scheduled_payment_date(frequency: str | None, anchor: date | None, count: int | None) -> date | None:
    """The last scheduled instalment, inclusive of the explicitly supplied first date."""
    if anchor is None or frequency is None:
        return None
    if frequency == "once":
        return anchor
    if count is None:
        return None
    days = {"daily": 1, "weekly": 7, "fortnightly": 14}.get(frequency)
    if days:
        return anchor + timedelta(days=(count - 1) * days)
    months = {"monthly": 1, "quarterly": 3, "yearly": 12}[frequency]
    month = anchor.year * 12 + anchor.month - 1 + (count - 1) * months
    return _month_date(month // 12, month % 12 + 1, anchor.day)


# A bank/mobile account linked to a loan contains ordinary cash transactions.
# Only a dedicated debt ledger or its exact loan sub-ledger has a debt balance.
# Replaying from the latest statement opening avoids guessing the order of rows
# on the same date. Older imports without an opening use their reported balance.
# A user-entered opening represents the close of its date. Only activity strictly
# after it can change the balance; a newer debt statement takes over as the anchor.
_LOAN_BALANCES = f"""
    SELECT l.id, l.kind, l.status, l.name, COALESCE(i.name, l.lender_other) AS lender_name,
           l.currency, l.amount, l.total_to_repay, l.tracking_mode, l.opening_balance, l.opening_balance_date,
           l.next_payment_on, l.payments_remaining, l.instalment, l.repayment_frequency, l.repayment_weekday,
           l.repayment_day_of_month, l.repayment_date, l.ends_on, l.interest_rate,
           COALESCE(l.starts_on, l.created_at::date) AS starts_on, CURRENT_DATE AS today,
           cash.nickname AS linked_account_name,
           activity.drawn_month, activity.repaid_month, activity.charges_month,
           activity.drawn_year, activity.repaid_year, activity.charges_year,
           CASE WHEN l.status = 'paid_off' THEN 0.00
                ELSE GREATEST(0.00, COALESCE(snapshot.balance, l.opening_balance,
                     CASE WHEN l.kind = 'loan' THEN COALESCE(l.total_to_repay, l.amount) ELSE 0.00 END)
                     + COALESCE(activity.change, 0)) END AS balance
    FROM loans l
    LEFT JOIN accounts cash ON cash.id = l.linked_account_id AND cash.user_id = l.user_id
    LEFT JOIN institutions i ON i.id = l.institution_id
    LEFT JOIN LATERAL (
        SELECT t.account_id, t.sub_ledger_id, t.txn_date, t.balance_after, si.period_end, si.loan_closing_balance
        FROM transactions t
        JOIN accounts owner ON owner.id = t.account_id AND owner.user_id = l.user_id
        LEFT JOIN statement_imports si ON si.id = t.import_id
        LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id AND sl.account_id = t.account_id
        WHERE ((t.account_id = l.ledger_account_id AND owner.account_type = l.kind AND t.sub_ledger_id IS NULL)
                OR (sl.id = l.linked_sub_ledger_id AND sl.role = 'loan'))
          AND t.source = 'statement' AND t.currency = l.currency
          AND (l.opening_balance_date IS NULL OR t.txn_date > l.opening_balance_date)
          AND t.balance_after IS NOT NULL AND t.txn_date <= CURRENT_DATE
        ORDER BY t.txn_date DESC, t.created_at DESC, t.id DESC
        LIMIT 1
    ) last_row ON true
    LEFT JOIN LATERAL (
        SELECT COALESCE(sis.opening_balance, si.opening_balance) AS balance,
               COALESCE(sis.opening_balance_date, si.opening_balance_date) AS day
        FROM statement_imports si
        LEFT JOIN statement_import_sub_ledgers sis
          ON sis.import_id = si.id AND sis.sub_ledger_id = last_row.sub_ledger_id
        WHERE si.account_id = last_row.account_id
          AND ((last_row.sub_ledger_id IS NULL AND si.opening_balance IS NOT NULL)
               OR sis.opening_balance IS NOT NULL)
          AND (l.opening_balance_date IS NULL
               OR COALESCE(sis.opening_balance_date, si.opening_balance_date) > l.opening_balance_date)
          AND COALESCE(sis.opening_balance_date, si.opening_balance_date) <= last_row.txn_date
        ORDER BY day DESC, si.created_at DESC
        LIMIT 1
    ) anchor ON true
    LEFT JOIN LATERAL (
        SELECT CASE WHEN last_row.period_end = last_row.txn_date AND last_row.loan_closing_balance IS NOT NULL
                    THEN last_row.loan_closing_balance
                    WHEN anchor.day IS NULL THEN last_row.balance_after ELSE
            anchor.balance + (SELECT SUM(CASE
                    WHEN t.loan_principal IS NOT NULL OR t.loan_interest IS NOT NULL THEN -COALESCE(t.loan_principal, 0)
                    WHEN t.direction = 'in' THEN t.amount ELSE -t.amount END)
                FROM transactions t WHERE t.account_id = last_row.account_id
                  AND t.sub_ledger_id IS NOT DISTINCT FROM last_row.sub_ledger_id
                  AND t.currency = l.currency AND t.source = 'statement'
                  AND t.txn_date BETWEEN anchor.day AND last_row.txn_date)
            END AS balance,
            LEAST(CURRENT_DATE, GREATEST(last_row.txn_date, last_row.period_end)) AS through_day
        WHERE last_row.txn_date IS NOT NULL
    ) snapshot ON true
    LEFT JOIN LATERAL (
        SELECT SUM(CASE WHEN kind IN ('repayment', 'overdraft_repayment') THEN -amount
                        WHEN l.kind = 'overdraft' AND kind = 'payout' THEN amount ELSE 0 END)
                   FILTER (WHERE txn_date > COALESCE(snapshot.through_day, l.opening_balance_date, '-infinity'::date)) AS change,
               COALESCE(SUM(amount) FILTER (WHERE kind = 'payout' AND this_month), 0.00) AS drawn_month,
               COALESCE(SUM(amount) FILTER (WHERE kind IN ('repayment', 'overdraft_repayment') AND this_month), 0.00) AS repaid_month,
               COALESCE(SUM(amount) FILTER (WHERE kind = 'charge' AND this_month), 0.00) AS charges_month,
               COALESCE(SUM(amount) FILTER (WHERE kind = 'payout' AND this_year), 0.00) AS drawn_year,
               COALESCE(SUM(amount) FILTER (WHERE kind IN ('repayment', 'overdraft_repayment') AND this_year), 0.00) AS repaid_year,
               COALESCE(SUM(amount) FILTER (WHERE kind = 'charge' AND this_year), 0.00) AS charges_year
        FROM ({LOAN_MOVEMENTS}) movements
        CROSS JOIN LATERAL (SELECT txn_date >= date_trunc('month', CURRENT_DATE) AS this_month,
                                   txn_date >= date_trunc('year', CURRENT_DATE) AS this_year) periods
    ) activity ON true
    WHERE l.user_id = $1
"""

_LIST_LOANS = _LOAN_BALANCES + """
      AND ($2::text IS NULL OR l.kind = $2)
      AND ($3::text IS NULL OR l.status = $3)
    ORDER BY lower(l.name), l.id
"""


def summarize_loan(row) -> dict:
    balance = row["balance"]
    repayment_target = row["total_to_repay"] or row["amount"]
    progress = None
    if row["kind"] == "loan" and repayment_target is not None:
        progress = max(Decimal(0), (repayment_target - balance) * 100 / repayment_target).quantize(Decimal("0.01"))
    anchor = row["next_payment_on"]
    frequency = row["repayment_frequency"]
    final_date = final_scheduled_payment_date(frequency, anchor, row["payments_remaining"])
    if frequency == "once" and anchor is None:
        final_date = row["repayment_date"]
    next_due = None
    if row["status"] == "active" and balance > 0:
        ends = row["ends_on"]
        if final_date and (ends is None or final_date < ends):
            ends = final_date
        next_due = next_repayment_date(
            frequency, starts=anchor or row["starts_on"], today=row["today"], ends=ends,
            day=anchor.day if anchor else row["repayment_day_of_month"],
            weekday=anchor.isoweekday() if anchor else row["repayment_weekday"], due=anchor or row["repayment_date"],
        )
    return {**row, "percent_paid_off": progress, "next_repayment_date": next_due,
            "final_scheduled_payment_date": final_date}


async def list_loans(pool: asyncpg.Pool, *, user_id: UUID, kind: str | None, status: str | None) -> list[dict]:
    rows = await pool.fetch(_LIST_LOANS, user_id, kind, status)
    return [summarize_loan(row) for row in rows]


async def get_loan_summary(conn: asyncpg.Connection, *, user_id: UUID, loan_id: UUID) -> dict | None:
    row = await conn.fetchrow(_LOAN_BALANCES + " AND l.id = $2", user_id, loan_id)
    return summarize_loan(row) if row is not None else None


async def get_loan_balances(conn: asyncpg.Connection, *, user_id: UUID, loan_ids: set[UUID]) -> dict[UUID, Decimal]:
    if not loan_ids:
        return {}
    rows = await conn.fetch(
        "SELECT id, balance FROM (" + _LOAN_BALANCES + " AND l.id = ANY($2::uuid[])) balances",
        user_id, list(loan_ids),
    )
    return {row["id"]: row["balance"] for row in rows}


async def get_overdraft_charges_by_loan(
    conn: asyncpg.Connection, *, user_id: UUID, loan_ids: set[UUID], from_date: date, to_date: date,
) -> dict[UUID, Decimal]:
    if not loan_ids:
        return {}
    rows = await conn.fetch(
        f"""
        SELECT l.id, COALESCE(SUM(m.amount), 0.00) AS charges
        FROM loans_all l
        LEFT JOIN LATERAL ({LOAN_MOVEMENTS}) m
          ON m.kind = 'charge' AND m.txn_date BETWEEN $3 AND $4
        WHERE l.user_id = $1 AND l.id = ANY($2::uuid[]) AND l.kind = 'overdraft'
        GROUP BY l.id
        """,
        user_id, list(loan_ids), from_date, to_date,
    )
    return {row["id"]: row["charges"] for row in rows}
