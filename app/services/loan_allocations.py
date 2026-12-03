"""Validate links from an existing cash transaction to a tracked loan."""
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, model_validator

from app.services.allocations import AllocationRejected

LoanRole = Literal["repayment", "payout", "charge", "overdraft_repayment"]


class LoanLink(BaseModel):
    loan_id: UUID | None = None
    loan_role: LoanRole | None = None

    @model_validator(mode="after")
    def check_link(self):
        if (self.loan_id is None) != (self.loan_role is None):
            raise ValueError("Choose a loan and its payment role together.")
        return self


def repayment_category(category: dict) -> bool:
    # Older accounts have the seeded Loan Repayment category with entry_type=general.
    return category.get("entry_type") == "loan_repayment" or (
        category.get("is_default") and category["name"] == "Loan Repayment" and category["type"] == "expense"
    )


async def owned_loans(conn, user_id: UUID, ids: set[UUID]) -> dict:
    if not ids:
        return {}
    rows = await conn.fetch(
        "SELECT id, kind, currency, status FROM loans WHERE user_id = $1 AND id = ANY($2::uuid[]) ORDER BY id FOR SHARE",
        user_id, list(ids),
    )
    loans = {r["id"]: r for r in rows}
    if ids - loans.keys():
        raise AllocationRejected(422, "Choose one of your tracked loans.")
    return loans


def validate_link(loan, role: LoanRole, row: dict, *, retained: bool = False) -> None:
    if loan["status"] != "active" and not retained:
        raise AllocationRejected(422, "Choose an active loan.")
    if loan["currency"] != row["currency"]:
        raise AllocationRejected(422, "The loan and transaction must use the same currency.")
    if row.get("account_type") in ("loan", "overdraft") or row.get("sub_ledger_role") == "loan":
        raise AllocationRejected(422, "Choose a transaction from the account the money moved through.")
    if row["direction"] != ("in" if role == "payout" else "out"):
        raise AllocationRejected(422, "The loan payment role doesn't match the transaction direction.")
    if (role == "repayment" and loan["kind"] != "loan") or (role == "overdraft_repayment" and loan["kind"] != "overdraft"):
        raise AllocationRejected(422, "The payment role doesn't match this type of loan.")


def default_repayment_category(categories):
    matches = [c for c in categories if repayment_category(c)]
    default = next((c for c in matches if c.get("is_default")), None)
    if not matches:
        raise AllocationRejected(422, "Choose a loan-repayment category.")
    return (default or matches[0])["id"]


def validate_category(role, category, transfer_reason=None, refund=False):
    if transfer_reason or refund:
        raise AllocationRejected(422, "A loan allocation cannot also be a transfer or refund.")
    if role in ("payout", "overdraft_repayment") and category is not None:
        raise AllocationRejected(422, "A payout or overdraft repayment takes no income or spending category.")
    if role == "repayment" and category is not None and not repayment_category(category):
        raise AllocationRejected(422, "Choose a loan-repayment category.")
    if role == "charge" and category is not None and (category["type"] != "expense" or category.get("entry_type") == "saving"):
        raise AllocationRejected(422, "Choose an expense category for loan charges.")
