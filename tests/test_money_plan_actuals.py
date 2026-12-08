from decimal import Decimal
from uuid import uuid4

from app.services.money_plan_actuals import plan_actuals


def allocation(**fields):
    return {
        "allocation_id": uuid4(), "category_id": None, "loan_id": None, "loan_role": None,
        "transfer_reason_id": None, "transfer_group_id": None, "direction": "out", "handled_as": None,
        "category_type": None, "category_entry_type": None, "account_type": "bank", "sub_ledger_role": None,
        "source_account_type": None, "source_sub_ledger_role": None, "source_account_id": None,
        "account_id": uuid4(), "original_amount": Decimal("20.00"), "alloc_amount": Decimal("15.00"),
        "txn_amount": Decimal("20.00"),
        **fields,
    }


def entry(**fields):
    return {
        "id": uuid4(), "kind": "expense", "entry_type": "general",
        "category_id": None, "loan_id": None, "account_id": None, **fields,
    }


def test_closed_actuals_use_linked_loans_and_net_savings_transfers():
    loan_id, saving_account_id, saving_category_id = uuid4(), uuid4(), uuid4()
    income = allocation(direction="in")
    repayment = allocation(loan_role="repayment", loan_id=loan_id)
    saving = allocation(
        direction="in", category_id=saving_category_id, account_id=saving_account_id,
        transfer_reason_id=uuid4(), transfer_group_id=uuid4(), account_type="money_market", source_account_type="bank",
    )
    paired = allocation(
        direction="out", source_account_id=saving_account_id, transfer_reason_id=saving["transfer_reason_id"],
        transfer_group_id=saving["transfer_group_id"], source_account_type="money_market",
    )
    planned_loan = entry(entry_type="loan_repayment", loan_id=loan_id)
    planned_saving = entry(entry_type="saving", account_id=saving_account_id)
    planned_category = entry(entry_type="saving", category_id=saving_category_id)
    transactions = {uuid4(): [row] for row in (income, repayment, saving, paired)}
    totals, actuals = plan_actuals(transactions, [planned_loan, planned_saving, planned_category])
    assert totals == {"income": Decimal(20), "spending": Decimal(0), "loan_repayments": Decimal(20), "savings": Decimal(20)}
    assert actuals == {planned_loan["id"]: Decimal(20), planned_saving["id"]: Decimal(20), planned_category["id"]: Decimal(0)}


def test_closed_actuals_do_not_attribute_a_shared_category_twice():
    category = uuid4()
    planned = [entry(category_id=category), entry(category_id=category)]
    spending = allocation(category_id=category, category_type="expense")
    totals, actuals = plan_actuals({uuid4(): [spending]}, planned)
    assert totals["spending"] == Decimal(20)
    assert actuals == {}
