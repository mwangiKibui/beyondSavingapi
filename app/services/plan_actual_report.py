from collections import defaultdict
from decimal import Decimal

from app.services.money_plan_actuals import plan_entry_bucket
from app.services.row_kind import ZERO

TOTAL_LABELS = {
    "income": "Income",
    "spending": "Spending",
    "savings": "Savings",
    "loan_repayments": "Loan repayments",
}
REPORT_COLUMNS = ["Section", "Name", "Planned", "Actual", "Difference", "Currency"]


def _comparison(planned: Decimal, actual: Decimal | None) -> dict:
    return {
        "planned": planned,
        "actual": actual,
        "difference": None if actual is None else actual - planned,
    }


def _combined_comparison(entries: list[dict]) -> dict:
    planned = sum((entry["planned"] for entry in entries), ZERO)
    values = [entry["actual"] for entry in entries]
    # An ambiguous line leaves the group comparison incomplete.
    actual = None if None in values else sum(values, ZERO)
    return _comparison(planned, actual)


def build_plan_actual_report(plan: dict) -> dict:
    savings = defaultdict(list)
    loans = defaultdict(list)
    entries = []

    for row in plan["entries"]:
        bucket = plan_entry_bucket(row)
        entry = {
            "id": row["id"],
            "label": row["label"],
            "kind": row["kind"],
            "entry_type": row["entry_type"],
            **_comparison(row["amount"] * row.get("occurrences", 1), plan["entry_actuals"].get(row["id"])),
        }
        entries.append(entry)

        if bucket == "savings":
            institution = row["institution_name"] or row["institution_other"] or row["account_provider"]
            savings[institution or "Unspecified institution"].append(entry)
        if bucket == "loan_repayments" and row["loan_id"]:
            loans[row["loan_id"]].append((row, entry))

    loan_rows = []
    for loan_id, matches in loans.items():
        row = matches[0][0]
        comparison = _combined_comparison([entry for _, entry in matches])
        loan_rows.append({
            "loan_id": loan_id,
            "lender": row["loan_lender_name"] or row["label"],
            "kind": row["loan_kind"],
            "planned_repayment": comparison["planned"],
            "actual_repayment": comparison["actual"],
            "balance": plan["loan_balances"].get(loan_id),
            "overdraft_charges": plan["overdraft_charges"].get(loan_id),
        })

    return {
        "plan_id": plan["id"],
        "name": plan["name"],
        "from_date": plan["first_day"],
        "to_date": plan["last_day"],
        "currency": plan["currency"].strip(),
        "totals": {key: _comparison(plan["summary"][key], plan["actual"][key]) for key in TOTAL_LABELS},
        "entries": entries,
        "savings_by_institution": [
            {"institution": institution, **_combined_comparison(group)}
            for institution, group in sorted(savings.items(), key=lambda item: item[0].casefold())
        ],
        "loans": loan_rows,
    }


def plan_actual_export_rows(report: dict) -> list[list[str]]:
    currency = report["currency"]

    def row(section: str, label: str, comparison: dict) -> list[str]:
        amounts = [comparison.get(field) for field in ("planned", "actual", "difference")]
        return [section, label, *(f"{amount:.2f}" if amount is not None else "—" for amount in amounts), currency]

    rows = [row("Total", TOTAL_LABELS[key], comparison) for key, comparison in report["totals"].items()]
    rows.extend(row("Entry", entry["label"], entry) for entry in report["entries"])
    rows.extend(row("Savings", item["institution"], item) for item in report["savings_by_institution"])
    for loan in report["loans"]:
        lender = loan["lender"]
        rows.append(row("Loan repayments", lender, _comparison(loan["planned_repayment"], loan["actual_repayment"])))
        rows.append(row("Current balance", lender, {"actual": loan["balance"]}))
        if loan["kind"] == "overdraft":
            rows.append(row("Overdraft charges", lender, {"actual": loan["overdraft_charges"]}))
    return rows
