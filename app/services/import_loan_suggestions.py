"""Suggest loan links for statement cash movements without filing them."""

import re
from collections import defaultdict
from decimal import Decimal
from uuid import UUID

from app.services.category_suggestions import Directory, rule_keys_for
from app.services.loan_allocations import repayment_category
from app.services.merchant_keys import RowKey

_FULIZA_NAMES = {"fuliza", "fuliza m pesa", "fuliza mpesa"}
_ROLES = {"overdraft_draw": ("payout", "in"), "overdraft_repayment": ("overdraft_repayment", "out")}
_LENDER_MARKERS = {"ncba": "aa loan repayment", "ncba bank": "aa loan repayment",
                   "mentor sacco": "loan recovery instant loan"}


def _words(value: str | None) -> str:
    return " ".join(re.findall(r"[^\W_]+", (value or "").casefold()))


def _names(loan: dict) -> set[str]:
    lender = _words(loan["lender"])
    return {lender, _LENDER_MARKERS.get(lender, lender)} - {""}


def _for_repayment(row: dict, key: RowKey, loans: list[dict], rules: list[dict]) -> dict | None:
    # The category suggestion can generalise across references. A loan link
    # must match the exact private reference, including any account suffix.
    remembered = {r["loan_id"] for r in rules if r["account_hash"] == key.account_hash}
    if remembered:
        return next((loan for loan in loans if loan["id"] in remembered), None) if len(remembered) == 1 else None

    printed = f" {_words(row['description'])} "
    matches = [loan for loan in loans if any(f" {name} " in printed for name in _names(loan))]
    if len(matches) != 1:
        return None
    loan = matches[0]
    expected = loan["instalment"]
    if expected is None and loan["repayment_frequency"] == "once":
        expected = loan["total_to_repay"] or loan["opening_balance"] or loan["amount"]
    return loan if expected == Decimal(str(row["amount"])) else None


def suggest_import_loans(
    rows: list[dict], *, keys: dict[UUID, RowKey], rules: list[dict], directory: Directory,
    categories: list[dict], preview: list[dict], loans: list[dict],
) -> dict[UUID, dict]:
    repayment_categories = {c["id"] for c in categories if repayment_category(c)}
    preview_categories = {
        p["transaction_id"]: p["suggestion"]["category_id"]
        for p in preview if p.get("suggestion") and p["suggestion"].get("kind", "category") == "category"
    }
    by_key = defaultdict(list)
    for rule in rules:
        if rule.get("loan_id") and rule["category_id"] in repayment_categories:
            by_key[(rule["key_kind"], rule["key_value"], rule["provider"], rule["direction"])].append(rule)
    suggestions = {}
    for row in rows:
        tid = row["id"]
        if (row.get("loan_id") or row.get("handling_accepted_at") or row.get("handling_dismissed")
                or row.get("is_transfer") or row.get("account_type") in ("loan", "overdraft")
                or row.get("sub_ledger_role") == "loan" or row["amount"] <= 0):
            continue
        key = keys[tid]
        candidates = [loan for loan in loans if loan["currency"] == row["currency"]]
        category_id = row.get("category_id") if row.get("handled_as") == "loan" else preview_categories.get(tid)
        if key.row_kind in _ROLES and not category_id:
            role, direction = _ROLES[key.row_kind]
            matches = [
                loan for loan in candidates
                if loan["kind"] == "overdraft" and _words(loan["lender"]) in _FULIZA_NAMES
                and loan["linked_account_id"] == row.get("account_id")
                and loan["linked_sub_ledger_id"] == row.get("sub_ledger_id")
            ]
            loan = matches[0] if len(matches) == 1 and row["direction"] == direction else None
        elif row["direction"] == "out" and category_id in repayment_categories:
            role = "repayment"
            matching_rules = [rule for rk in rule_keys_for(key, directory) for rule in by_key[(*rk, "out")]]
            ordinary_loans = [candidate for candidate in candidates if candidate["kind"] == "loan"]
            loan = _for_repayment(row, key, ordinary_loans, matching_rules)
        else:
            continue
        if loan:
            suggestions[tid] = {"loan_id": loan["id"], "loan_name": loan["display_name"], "loan_role": role}
    return suggestions
