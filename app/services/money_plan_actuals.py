from collections import defaultdict
from decimal import Decimal
from uuid import UUID

from app.services.row_kind import (
    ZERO,
    allocation_transfer_saving,
    is_saving_place,
    kind_of_row,
    saved_amount,
    transaction_saving,
)

_BUCKETS = {
    "income": "income",
    "spending": "spending",
    "refund": "spending",
    "loan_repayment": "loan_repayments",
    "saving": "savings",
}


def plan_entry_bucket(entry) -> str:
    if entry["kind"] == "income":
        return "income"
    return _BUCKETS.get(entry["entry_type"], "spending")


def _entry_key(entry) -> tuple[str, str, UUID] | None:
    if entry["entry_type"] == "loan_repayment" and entry["loan_id"]:
        return "loan_repayments", "loan", entry["loan_id"]
    if entry["entry_type"] == "saving" and entry["account_id"]:
        return "savings", "account", entry["account_id"]
    if entry["category_id"]:
        return plan_entry_bucket(entry), "category", entry["category_id"]
    return None


def _saving_account(row: dict) -> UUID | None:
    if row["transfer_reason_id"] is not None and not is_saving_place(row["account_type"], row["sub_ledger_role"]):
        return row["source_account_id"]
    return row["account_id"]


def plan_actuals(
    transactions: dict[UUID, list[dict]], entries, *, plan_id: UUID | None = None,
) -> tuple[dict[str, Decimal], dict[UUID, Decimal]]:
    totals = dict.fromkeys(_BUCKETS.values(), ZERO)
    by_key = defaultdict(list)
    entry_buckets = {}
    for entry in entries:
        entry_buckets[entry["id"]] = plan_entry_bucket(entry)
        key = _entry_key(entry)
        if key is not None:
            by_key[key].append(entry["id"])
    # Where several lines share a category or link, there is no way to tell
    # which line the allocation belongs to. Leave those amounts unspecified.
    actuals = {ids[0]: ZERO for ids in by_key.values() if len(ids) == 1}

    for transaction_rows in transactions.values():
        # The report query filters the transaction's currency, even when an
        # allocation has been converted to a different budget currency.
        rows = [
            {**row, "alloc_amount": row["original_amount"]} for row in transaction_rows
            if row.get("money_plan_id") in (None, plan_id)
        ]
        if not rows:
            continue
        totals["savings"] += transaction_saving(rows)
        for row in rows:
            if row["allocation_id"] is None:
                continue
            kind = kind_of_row(row)
            amount = row["alloc_amount"]
            if kind == "transfer":
                amount = allocation_transfer_saving(row)
                if amount:
                    kind = "saving"
            elif row["loan_role"] in ("repayment", "overdraft_repayment"):
                kind = "loan_repayment"
            elif kind == "saving":
                amount = saved_amount(
                    handled_as=row["handled_as"], direction=row["direction"],
                    sub_ledger_role=row["sub_ledger_role"], amount=amount,
                )
            elif kind == "refund":
                amount = -amount

            bucket = _BUCKETS.get(kind)
            if bucket is None:
                continue
            if bucket != "savings":
                totals[bucket] += amount
            if row.get("money_plan_id") is not None:
                continue
            explicit_id = row.get("money_plan_entry_id")
            if explicit_id is not None:
                if entry_buckets.get(explicit_id) == bucket:
                    actuals[explicit_id] = actuals.get(explicit_id, ZERO) + amount
                continue
            linked = []
            if kind == "loan_repayment" and row["loan_id"] is not None:
                linked = by_key.get((bucket, "loan", row["loan_id"]), [])
            if kind == "saving" and (account_id := _saving_account(row)) is not None:
                linked = by_key.get((bucket, "account", account_id), [])
            if not linked and row["category_id"] is not None:
                linked = by_key.get((bucket, "category", row["category_id"]), [])
            if len(linked) == 1:
                actuals[linked[0]] += amount
    return totals, actuals
