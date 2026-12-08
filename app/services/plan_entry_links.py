from decimal import Decimal
from typing import Literal
from uuid import UUID

from app.services.allocations import AllocationRejected
from app.services.money_plan_status import plan_end_day, plan_start_day
from app.services.row_kind import is_debt_ledger
from app.services.sub_ledger_roles import SAVING_ROLES

PlanEntryLinkKind = Literal["expense", "income", "saving", "loan_repayment", "refund", "none", "transfer", "borrowed"]

_ENTRY_KIND = {
    "expense": ("expense", "general"),
    "refund": ("expense", "general"),
    "income": ("income", "general"),
    "saving": ("expense", "saving"),
    "loan_repayment": ("expense", "loan_repayment"),
}

# An early start changes plan status, but report attribution remains scoped
# to the planned window.
_PLAN_DATES = f"{plan_start_day('p.')} AS first_day, {plan_end_day('p.')} AS last_day"
_ENTRY_FIELDS = """e.id, e.plan_id, e.kind, e.entry_type, e.label, e.amount, e.category_id, e.loan_id,
    p.name AS plan_name, p.currency, p.starts_at, p.ends_at"""


def split_link_kind(transaction, *, category=None, loan_role=None, transfer_reason_id=None, refund=False) -> str:
    if transfer_reason_id is not None:
        return "transfer"
    if loan_role in ("repayment", "overdraft_repayment"):
        return "loan_repayment"
    if loan_role == "payout":
        return "borrowed"
    if refund:
        return "refund"
    if transaction.get("handled_as") == "saving":
        return "saving"
    if category and category.get("entry_type") == "saving":
        return "saving"
    if category and category.get("entry_type") == "loan_repayment":
        return "loan_repayment"
    return "income" if transaction["direction"] == "in" else "expense"


def _compatible_transaction(transaction, kind: str) -> bool:
    if is_debt_ledger(transaction):
        return False
    if kind == "saving":
        return transaction["direction"] == "out" or transaction.get("sub_ledger_role") in SAVING_ROLES
    if kind in ("income", "refund"):
        return transaction["direction"] == "in"
    return kind in ("expense", "loan_repayment") and transaction["direction"] == "out"


async def validate_plan_entry_link(
    conn, *, user_id: UUID, entry_id: UUID, transactions: list[dict], kind: str, loan_id: UUID | None,
) -> None:
    if not transactions:
        return
    entry = await conn.fetchrow(
        f"""
        SELECT {_ENTRY_FIELDS}, {_PLAN_DATES}
        FROM money_plan_entries e JOIN money_plans p ON p.id = e.plan_id
        WHERE e.id = $1 AND p.user_id = $2 AND p.status <> 'archived'
        FOR SHARE OF p, e
        """,
        entry_id, user_id,
    )
    if entry is None:
        raise AllocationRejected(422, "Choose an available entry from one of your plans.")
    if _ENTRY_KIND.get(kind) != (entry["kind"], entry["entry_type"]) or (
        loan_id is not None and entry["loan_id"] is not None and entry["loan_id"] != loan_id
    ):
        raise AllocationRejected(422, "The plan entry does not match this allocation type.")
    if any(
        not _compatible_transaction(transaction, kind)
        or transaction["currency"] != entry["currency"]
        or not entry["first_day"] <= transaction["txn_date"] <= entry["last_day"]
        for transaction in transactions
    ):
        raise AllocationRejected(422, "The plan entry must cover the transaction date and currency.")


_NO_PLAN_CATEGORIES = """NOT EXISTS (
    SELECT 1 FROM money_plan_entries e WHERE e.plan_id = p.id AND e.category_id IS NOT NULL
)"""


async def validate_open_plan_link(
    conn, *, user_id: UUID, plan_id: UUID, transactions: list[dict], category_id: UUID | None,
) -> None:
    plan = await conn.fetchrow(
        f"""
        SELECT p.currency, {_PLAN_DATES}
        FROM money_plans p WHERE p.id = $1 AND p.user_id = $2 AND p.status <> 'archived'
          AND {_NO_PLAN_CATEGORIES}
        FOR SHARE OF p
        """,
        plan_id, user_id,
    )
    if category_id is not None or plan is None or any(
        is_debt_ledger(row) or row["currency"] != plan["currency"]
        or not plan["first_day"] <= row["txn_date"] <= plan["last_day"] for row in transactions
    ):
        raise AllocationRejected(422, "Choose a plan without categories that covers this transaction date and currency.")


async def open_plan_suggestions(pool, *, user_id: UUID, transaction: dict) -> list[dict]:
    if is_debt_ledger(transaction):
        return []
    rows = await pool.fetch(
        f"""
        SELECT p.id, p.id AS plan_id, p.name AS plan_name, p.name AS label,
               p.starts_at, p.ends_at, p.currency, 'plan' AS entry_type
        FROM money_plans p WHERE p.user_id = $1 AND p.status <> 'archived' AND p.currency = $2
          AND $3::date BETWEEN {plan_start_day('p.')} AND {plan_end_day('p.')}
          AND {_NO_PLAN_CATEGORIES}
        ORDER BY p.starts_at DESC, p.id LIMIT 20
        """, user_id, transaction["currency"], transaction["txn_date"],
    )
    return [dict(row) for row in rows]


async def has_plan_for_transaction(pool, *, user_id: UUID, transaction: dict) -> bool:
    if is_debt_ledger(transaction):
        return False
    return await pool.fetchval(
        f"""
        SELECT EXISTS (
            SELECT 1 FROM money_plans p
            WHERE p.user_id = $1 AND p.status <> 'archived' AND p.currency = $2
              AND $3::date BETWEEN {plan_start_day('p.')} AND {plan_end_day('p.')}
        )
        """,
        user_id, transaction["currency"], transaction["txn_date"],
    )


async def suggest_upload_plan_entries(
    conn, *, user_id: UUID, transactions: list[dict], kind: PlanEntryLinkKind,
    category_id: UUID, loan_id: UUID | None,
) -> dict[UUID, UUID]:
    if kind not in _ENTRY_KIND:
        return {}
    eligible = [transaction for transaction in transactions if _compatible_transaction(transaction, kind)]
    if not eligible:
        return {}
    entry_kind, entry_type = _ENTRY_KIND[kind]
    rows = await conn.fetch(
        f"""
        SELECT t.id AS transaction_id, matched.id AS entry_id
        FROM unnest($6::uuid[], $7::date[], $8::text[], $9::uuid[], $10::numeric[])
            AS t(id, txn_date, currency, account_id, amount)
        JOIN LATERAL (
            SELECT e.id
            FROM money_plan_entries e JOIN money_plans p ON p.id = e.plan_id
            WHERE p.user_id = $1 AND p.status <> 'archived' AND p.currency = t.currency
              AND t.txn_date BETWEEN {plan_start_day('p.')} AND {plan_end_day('p.')}
              AND e.kind = $2 AND e.entry_type = $3 AND e.category_id = $4
              AND ($5::uuid IS NULL OR e.loan_id IS NULL OR e.loan_id = $5)
            ORDER BY {plan_end_day('p.')} - {plan_start_day('p.')},
                     (e.loan_id = $5) DESC NULLS LAST, (e.account_id = t.account_id) DESC NULLS LAST,
                     ABS(e.amount - t.amount), ABS(e.expected_date - t.txn_date) NULLS LAST,
                     p.starts_at DESC, e.id
            LIMIT 1
        ) matched ON true
        """,
        user_id, entry_kind, entry_type, category_id, loan_id,
        [row["id"] for row in eligible], [row["txn_date"] for row in eligible],
        [row["currency"] for row in eligible], [row["account_id"] for row in eligible],
        [row["amount"] - row["allocated"] for row in eligible],
    )
    return {row["transaction_id"]: row["entry_id"] for row in rows}


async def suggest_plan_entries(
    pool, *, user_id: UUID, transaction: dict, kind: PlanEntryLinkKind,
    category_id: UUID | None, loan_id: UUID | None, amount: Decimal | None,
    prefer_shorter_window: bool = False,
) -> list[dict]:
    open_plans = await open_plan_suggestions(pool, user_id=user_id, transaction=transaction) if category_id is None else []
    if kind not in _ENTRY_KIND or not _compatible_transaction(transaction, kind):
        return open_plans
    entry_kind, entry_type = _ENTRY_KIND[kind]
    rows = await pool.fetch(
        f"""
        SELECT {_ENTRY_FIELDS}
        FROM money_plan_entries e JOIN money_plans p ON p.id = e.plan_id
        WHERE p.user_id = $1 AND p.status <> 'archived' AND p.currency = $2
          AND $3::date BETWEEN {plan_start_day('p.')} AND {plan_end_day('p.')}
          AND e.kind = $4 AND e.entry_type = $5
          AND ($7::uuid IS NULL OR e.category_id = $7)
          AND ($6::uuid IS NULL OR e.loan_id IS NULL OR e.loan_id = $6)
        ORDER BY CASE WHEN $10 THEN {plan_end_day('p.')} - {plan_start_day('p.')} END,
                 (e.loan_id = $6) DESC NULLS LAST,
                 (e.account_id = $8) DESC NULLS LAST,
                 ABS(e.amount - $9) <= GREATEST(e.amount, $9) / 10 DESC,
                 ABS(e.amount - $9), ABS(e.expected_date - $3::date) NULLS LAST, p.starts_at DESC, e.id
        LIMIT 20
        """,
        user_id, transaction["currency"], transaction["txn_date"], entry_kind, entry_type,
        loan_id, category_id, transaction["account_id"], amount if amount is not None else transaction["amount"], prefer_shorter_window,
    )
    return [dict(row) for row in rows] + open_plans
