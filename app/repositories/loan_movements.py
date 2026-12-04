from app.services import fuliza

# These correlated queries use "l" for the current, owner-scoped loan. Explicit
# links are authoritative, including partial allocations. Detection reads the
# original cash rows, so tracking works for imports made before the facility
# was created, without copying a transaction or altering a cash balance.
_LINKED = """
    SELECT t.id AS transaction_id, t.txn_date, t.description, t.direction, t.currency, al.loan_role AS kind,
           SUM(al.original_amount) AS amount, t.account_id, t.transfer_group_id
    FROM allocations al JOIN transactions t ON t.id = al.transaction_id
    JOIN accounts a ON a.id = t.account_id AND a.user_id = l.user_id
    WHERE al.loan_id = l.id AND al.original_currency = l.currency AND t.currency = l.currency
      AND t.txn_date <= CURRENT_DATE
    GROUP BY t.id, t.txn_date, t.description, t.direction, t.currency, al.loan_role, t.account_id, t.transfer_group_id
"""

_FULIZA_NAMES = "('fuliza', 'fuliza m-pesa', 'fuliza mpesa')"
_INFERRED = rf"""
    SELECT t.id AS transaction_id, t.txn_date, t.description, t.direction, t.currency, event.kind,
           t.amount, t.account_id, t.transfer_group_id
    FROM transactions t
    JOIN accounts a ON a.id = t.account_id AND a.user_id = l.user_id
    LEFT JOIN institutions lender ON lender.id = l.institution_id
    CROSS JOIN LATERAL (
        SELECT CASE WHEN t.direction = 'in' AND t.description ~* '{fuliza.DRAW}' THEN 'payout'
                    WHEN t.direction = 'out' AND t.description ~* '{fuliza.REPAYMENT}' THEN 'overdraft_repayment'
                    WHEN t.direction = 'out' AND t.description ~* '{fuliza.CHARGE}' THEN 'charge' END AS kind
    ) event
    WHERE l.kind = 'overdraft' AND a.id = l.linked_account_id
      AND a.account_type = 'mobile_money' AND lower(trim(a.provider)) IN ('m-pesa', 'mpesa')
      AND lower(trim(COALESCE(lender.name, l.lender_other))) IN {_FULIZA_NAMES}
      AND t.source = 'statement' AND t.currency = l.currency AND t.txn_date <= CURRENT_DATE
      AND t.sub_ledger_id IS NOT DISTINCT FROM l.linked_sub_ledger_id
      AND NOT t.handling_dismissed AND t.transfer_group_id IS NULL AND event.kind IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM allocations al WHERE al.transaction_id = t.id AND al.loan_id IS NOT NULL)
      AND NOT EXISTS (
          SELECT 1 FROM loans other LEFT JOIN institutions i ON i.id = other.institution_id
          WHERE other.user_id = l.user_id AND other.id <> l.id AND other.kind = 'overdraft'
            AND other.linked_account_id = a.id AND other.linked_sub_ledger_id IS NOT DISTINCT FROM t.sub_ledger_id
            AND lower(trim(COALESCE(i.name, other.lender_other))) IN {_FULIZA_NAMES}
            -- Multiple active facilities are ambiguous. After replacement, only the
            -- active facility may infer new rows beyond its end-of-day opening.
            AND (l.status <> 'active' OR other.status = 'active'
                 OR t.txn_date <= COALESCE(l.opening_balance_date, l.starts_on, l.created_at::date))
      )
"""

LOAN_MOVEMENTS = _LINKED + " UNION ALL " + _INFERRED
