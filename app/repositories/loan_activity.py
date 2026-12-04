from calendar import monthrange
from datetime import date
from decimal import ROUND_CEILING
from uuid import UUID

import asyncpg

from app.repositories.loan_movements import LOAN_MOVEMENTS
from app.repositories.loans import final_scheduled_payment_date, get_loan_summary

# Linked splits are authoritative for their transaction. A lender's statement
# is an additional source only on the dedicated debt ledger or exact sub-ledger.
# A paired transfer or a Mentor recovery document identifies mirrored cash and
# debt entries. Same-day payments of equal size alone cannot establish a match.
_ACTIVITY = rf"""
    WITH loan AS (
        SELECT * FROM loans WHERE id = $2 AND user_id = $1
    ), linked AS (
        SELECT movements.* FROM loan l CROSS JOIN LATERAL ({LOAN_MOVEMENTS}) movements
    ), ledger AS (
        SELECT t.id AS transaction_id, t.txn_date, t.description, t.direction, t.currency, t.amount,
               t.account_id, t.transfer_group_id, t.loan_principal, t.loan_interest, t.balance_after,
               lower(a.provider) = 'mentor sacco' AND t.direction = 'out'
                 AND t.description ~* '(^|\s)loan recovery\(int\. paid\M' AS interest_payment,
               CASE WHEN lower(a.provider) = 'mentor sacco' AND t.direction = 'out'
                    THEN substring(upper(t.description) FROM '^(ATRC-[0-9]+)\s+LOAN RECOVERY\((?:INT|PRN)\. PAID\M')
               END AS recovery_ref
        FROM loan l JOIN transactions t ON t.source = 'statement' AND t.currency = l.currency AND t.txn_date <= CURRENT_DATE
        JOIN accounts a ON a.id = t.account_id AND a.user_id = l.user_id
        LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id AND sl.account_id = a.id
        WHERE (t.account_id = l.ledger_account_id AND a.account_type = l.kind AND t.sub_ledger_id IS NULL)
           OR (sl.id = l.linked_sub_ledger_id AND sl.role = 'loan')
    ), activity AS (
        SELECT transaction_id, txn_date, description, direction, currency, amount, kind FROM linked
        UNION ALL
        SELECT d.transaction_id, d.txn_date, d.description, d.direction, d.currency, d.amount, 'statement'
        FROM ledger d
        WHERE NOT EXISTS (
            SELECT 1 FROM linked c WHERE c.transaction_id = d.transaction_id
               OR c.transfer_group_id = d.transfer_group_id
               OR (d.recovery_ref IS NOT NULL AND c.account_id = d.account_id AND c.txn_date = d.txn_date
                   AND c.kind = 'repayment'
                   AND d.recovery_ref = substring(upper(c.description) FROM '^(ATRC-[0-9]+)\s+LOAN RECOVERY:-'))
        )
    )
    SELECT stats.total, interest.interest_paid, page.*,
           detail.loan_principal AS principal, detail.loan_interest AS interest,
           CASE WHEN detail.loan_principal IS NOT NULL OR detail.loan_interest IS NOT NULL
                THEN detail.balance_after END AS balance_owed
    FROM (SELECT count(*) AS total FROM activity) stats
    CROSS JOIN (
        SELECT sum(COALESCE(loan_interest, CASE WHEN interest_payment THEN amount END)) AS interest_paid FROM ledger
    ) interest
    LEFT JOIN (
        SELECT * FROM activity ORDER BY txn_date DESC, transaction_id DESC, kind LIMIT $3 OFFSET $4
    ) page ON true
    LEFT JOIN ledger detail ON detail.transaction_id = page.transaction_id
    ORDER BY page.txn_date DESC, page.transaction_id DESC, page.kind
"""


def projected_end(loan: dict) -> date | None:
    if loan["status"] != "active" or not loan["balance"]:
        return None
    # A stated end date or finite repayment schedule takes precedence.
    known = loan["final_scheduled_payment_date"] or loan["ends_on"]
    if known:
        # An expired schedule remains in the loan terms. An outstanding loan
        # has no future payoff estimate once that schedule has run out.
        return known if known >= loan["today"] else None
    due = loan["next_repayment_date"]
    instalment = loan["instalment"]
    if not due or not instalment or (loan["total_to_repay"] is None and loan["interest_rate"] != 0):
        return None
    count = int((loan["balance"] / instalment).to_integral_value(rounding=ROUND_CEILING))
    frequency = loan["repayment_frequency"]
    try:
        end = final_scheduled_payment_date(frequency, due, count)
        if end and frequency in ("monthly", "quarterly", "yearly"):
            # If the next date was clamped to February, preserve the original
            # due day for later months and leap years.
            anchor = loan["next_payment_on"] or loan["repayment_date"]
            day = anchor.day if anchor else loan["repayment_day_of_month"]
            if day:
                return end.replace(day=min(day, monthrange(end.year, end.month)[1]))
        return end
    except (OverflowError, ValueError):
        return None


async def get_loan_activity(conn: asyncpg.Connection, *, user_id: UUID, loan_id: UUID, limit: int, offset: int) -> dict | None:
    loan = await get_loan_summary(conn, user_id=user_id, loan_id=loan_id)
    if loan is None:
        return None
    rows = await conn.fetch(_ACTIVITY, user_id, loan_id, limit, offset)
    fields = ("transaction_id", "txn_date", "description", "direction", "currency", "amount", "kind")
    return {
        "total": rows[0]["total"],
        "interest_paid": rows[0]["interest_paid"],
        "projected_end_date": projected_end(loan),
        "items": [
            {field: row[field] for field in (*fields, "principal", "interest", "balance_owed")}
            for row in rows if row["transaction_id"] is not None
        ],
    }
