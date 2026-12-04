"""ab-253 PR 3: "use this from now on" (update_rule) when a row is
categorised later, outside the import confirm."""

import logging
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app
from app.services.category_suggestions import Directory
from app.services.rule_updates import plan_preferred

SECRET = "test-secret"
FUEL, RENT = uuid4(), uuid4()


def row(description, *, provider="M-Pesa", direction="out", amount=1000.0):
    return {"id": uuid4(), "description": description, "direction": direction, "amount": amount,
            "provider": provider}


# --- plan_preferred (pure) ------------------------------------------------


def test_plans_one_preference_per_row_key():
    r = row("Merchant Payment to 6123456 - RUBIS ENERGY LTD", amount=3000)
    plan = plan_preferred([r], {r["id"]: FUEL}, secret=SECRET, directory=Directory.from_rows([], blocked=[]))
    assert plan == [{"key_kind": "till", "key_value": "6123456", "provider": None, "account_hash": None,
                     "direction": "out", "category_id": FUEL, "amount": 3000.0}]


def test_blocked_number_prefers_by_name():
    r = row("Pay Bill Online to 222222 - ECITIZEN Acc. ABC123")
    d = Directory.from_rows([], blocked=[{"number_kind": "paybill", "number": "222222"}])
    plan = plan_preferred([r], {r["id"]: RENT}, secret=SECRET, directory=d)
    assert (plan[0]["key_kind"], plan[0]["key_value"]) == ("name", "ECITIZEN")


def test_reference_keeps_its_provider_and_rows_without_a_key_are_skipped():
    ref = row("IB Outgoing Mobile Payments PayBill FTX26232ABCDE 123456", provider="NCBA Bank")
    none = row("OverDraft of Credit Party", direction="in")
    plan = plan_preferred([ref, none], {ref["id"]: RENT, none["id"]: FUEL}, secret=SECRET,
                          directory=Directory.from_rows([], blocked=[]))
    assert len(plan) == 1 and plan[0]["provider"] == "NCBA Bank" and plan[0]["key_kind"] == "reference"


def test_same_key_twice_in_one_request_keeps_the_last_choice():
    a = row("Merchant Payment to 6123456 - RUBIS ENERGY LTD")
    b = row("Merchant Payment to 6123456 - RUBIS ENERGY LTD")
    plan = plan_preferred([a, b], {a["id"]: FUEL, b["id"]: RENT}, secret=SECRET,
                          directory=Directory.from_rows([], blocked=[]))
    assert [p["category_id"] for p in plan] == [RENT]


async def test_remember_preferred_uses_the_shared_directory_for_blocked_numbers(monkeypatch):
    """ab-300: remember_preferred reads the cached Directory, so a blocked
    number still keys the preference by name."""
    from app.services import rule_updates

    r = row("Pay Bill Online to 222222 - ECITIZEN Acc. ABC123")
    blocked = Directory.from_rows([], blocked=[{"number_kind": "paybill", "number": "222222"}])
    get_directory = AsyncMock(return_value=blocked)
    save = AsyncMock()
    monkeypatch.setattr(rule_updates, "get_directory", get_directory)
    monkeypatch.setattr(rule_updates, "get_rows_for_rule_update", AsyncMock(return_value=[r]))
    monkeypatch.setattr(rule_updates, "set_preferred_rules", save)

    assert await rule_updates.remember_preferred(object(), user_id=uuid4(), choice_by_transaction={r["id"]: RENT},
                                                 secret=SECRET) == 1
    get_directory.assert_awaited_once()
    plan = save.call_args.kwargs["preferences"][0]
    assert (plan["key_kind"], plan["key_value"]) == ("name", "ECITIZEN")


# --- endpoints --------------------------------------------------------------

TRANSACTION_ID = uuid4()
CATEGORY_ID = uuid4()
TRANSACTION_ROW = {"id": str(TRANSACTION_ID), "account_id": str(uuid4()), "txn_date": "2026-09-01", "amount": 1000.0,
                   "currency": "KES", "direction": "out", "counterparty": None, "description": "X",
                   "balance_after": None, "status": "unreconciled", "import_id": str(uuid4()), "sub_ledger_id": None,
                   "sub_ledger_name": None}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def setup(monkeypatch, allocation_pool):
    pool = allocation_pool
    user_id = uuid4()
    app.dependency_overrides[get_pool] = lambda: pool
    app.dependency_overrides[get_current_user_id] = lambda: user_id
    mocks = {
        "get_transaction": AsyncMock(return_value=TRANSACTION_ROW),
        "get_allocations": AsyncMock(return_value=[]),
        "get_categories_by_ids": AsyncMock(return_value=[{"id": CATEGORY_ID, "name": "Fuel", "type": "expense"}]),
        "insert_allocations": AsyncMock(),
        "generate_budget_alerts": AsyncMock(),
        "get_transactions_with_allocated": AsyncMock(return_value=[
            {"id": TRANSACTION_ID, "amount": 1000.0, "allocated": 0, "currency": "KES", "direction": "out",
             "txn_date": None, "import_id": uuid4()}]),
        "insert_bulk_allocations": AsyncMock(),
        "remember_preferred": AsyncMock(return_value=1),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(f"app.api.transactions.{name}", mock)
    yield {"user_id": user_id, "pool": pool, **mocks}
    app.dependency_overrides.pop(get_pool, None)
    app.dependency_overrides.pop(get_current_user_id, None)


def split(category_id=CATEGORY_ID, amount=1000.0, **kw):
    return {"category_id": str(category_id) if category_id else None, "amount": amount, **kw}


def test_single_category_with_update_rule_is_remembered(client, setup):
    url = f"/transactions/{TRANSACTION_ID}/allocations"
    response = client.post(url, json={"allocations": [split()], "update_rule": True})
    assert response.status_code == 201
    assert response.json()["rule_remembered"] is True
    kwargs = setup["remember_preferred"].call_args.kwargs
    assert kwargs["user_id"] == setup["user_id"]
    assert kwargs["choice_by_transaction"] == {TRANSACTION_ID: CATEGORY_ID}


def test_update_rule_defaults_to_off(client, setup):
    client.post(f"/transactions/{TRANSACTION_ID}/allocations", json={"allocations": [split()]})
    setup["remember_preferred"].assert_not_awaited()


def test_splits_and_no_category_teach_nothing(client, setup):
    url = f"/transactions/{TRANSACTION_ID}/allocations"
    other = uuid4()
    setup["get_categories_by_ids"].return_value = [{"id": CATEGORY_ID, "name": "Fuel", "type": "expense"},
                                                   {"id": other, "name": "Rent", "type": "expense"}]
    client.post(url, json={"allocations": [split(amount=500), split(other, amount=500)], "update_rule": True})
    client.post(url, json={"allocations": [split(None)], "update_rule": True})
    client.post(url, json={"allocations": [split(amount=500), split(None, amount=500)], "update_rule": True})
    setup["remember_preferred"].assert_not_awaited()


def test_two_splits_of_the_same_category_still_teach(client, setup):
    client.post(f"/transactions/{TRANSACTION_ID}/allocations",
                json={"allocations": [split(amount=400), split(amount=600)], "update_rule": True})
    setup["remember_preferred"].assert_awaited_once()


def test_a_learning_failure_never_fails_the_allocation(client, setup, caplog):
    setup["remember_preferred"].side_effect = RuntimeError("rules down")
    with caplog.at_level(logging.ERROR):
        response = client.post(f"/transactions/{TRANSACTION_ID}/allocations",
                               json={"allocations": [split()], "update_rule": True})
    assert response.status_code == 201
    assert response.json()["rule_remembered"] is False
    assert "remembering" in caplog.text


def test_bulk_allocate_update_rule(client, setup):
    body = {"transaction_ids": [str(TRANSACTION_ID)], "category_id": str(CATEGORY_ID), "update_rule": True}
    response = client.post("/transactions/bulk-allocate", json=body)
    assert response.status_code == 201
    assert response.json()["remembered_count"] == 1
    assert setup["remember_preferred"].call_args.kwargs["choice_by_transaction"] == {TRANSACTION_ID: CATEGORY_ID}


def test_bulk_allocate_without_a_category_teaches_nothing(client, setup):
    body = {"transaction_ids": [str(TRANSACTION_ID)], "update_rule": True}
    client.post("/transactions/bulk-allocate", json=body)
    setup["remember_preferred"].assert_not_awaited()

REASON, SOURCE_ACCOUNT, SOURCE_LEDGER = uuid4(), uuid4(), uuid4()


@pytest.fixture
def transfer_setup(setup, monkeypatch):
    for name, value in [
        ("get_transfer_reasons_by_ids", REASON),
        ("get_accounts_by_ids", SOURCE_ACCOUNT),
        ("get_sub_ledgers_by_ids", SOURCE_LEDGER),
    ]:
        monkeypatch.setattr(f"app.api.transactions.{name}", AsyncMock(return_value=[{"id": value}]))
    return setup


def transfer_split(amount=1000.0, **source):
    return {"transfer_reason_id": str(REASON), "amount": amount, **source}


@pytest.mark.parametrize("source, expected", [
    ({"source_account_id": str(SOURCE_ACCOUNT)}, {"source_account_id": SOURCE_ACCOUNT}),
    ({"source_sub_ledger_id": str(SOURCE_LEDGER)}, {"source_sub_ledger_id": SOURCE_LEDGER}),
    ({"source_description": "  My other wallet  "}, {}),
])
def test_transfer_remembers_its_reason_and_only_tracked_destinations(client, transfer_setup, source, expected, monkeypatch):
    # Exercise the private writer used by the route. The shared vote and keyword writers are never involved.
    from app.services import rule_updates

    r = {**row("Merchant Payment to 6123456 - RUBIS ENERGY LTD"), "id": TRANSACTION_ID}
    monkeypatch.setattr("app.api.transactions.remember_preferred", rule_updates.remember_preferred)
    reader = AsyncMock(return_value=[r])
    writer = AsyncMock()
    monkeypatch.setattr(rule_updates, "get_rows_for_rule_update", reader)
    monkeypatch.setattr(rule_updates, "get_directory", AsyncMock(return_value=Directory.from_rows([], blocked=[])))
    monkeypatch.setattr(rule_updates, "set_preferred_rules", writer)
    response = client.post(f"/transactions/{TRANSACTION_ID}/allocations",
                           json={"allocations": [transfer_split(**source)], "update_rule": True})
    assert response.status_code == 201, response.text
    assert response.json()["rule_remembered"] is True
    assert reader.await_args.kwargs == {"transaction_ids": [TRANSACTION_ID], "user_id": transfer_setup["user_id"]}
    if "source_description" in source:
        assert transfer_setup["insert_allocations"].await_args.kwargs["source_descriptions"] == ["My other wallet"]
    pref, = writer.await_args.kwargs["preferences"]
    assert pref == {
        "key_kind": "till", "key_value": "6123456", "provider": None, "account_hash": None,
        "direction": "out", "amount": 1000.0, "category_id": None, "transfer_reason_id": REASON,
        "source_account_id": None, "source_sub_ledger_id": None, **expected,
    }


@pytest.mark.parametrize("splits, flags, imported", [
    ([transfer_split(source_description="Wallet")], {}, True),
    ([transfer_split(source_description="Wallet")], {"update_rule": False}, True),
    ([transfer_split(500, source_description="Wallet"), split(amount=500)], {"update_rule": True}, True),
    ([transfer_split(500, source_description="Wallet"), transfer_split(500, source_description="Other")],
     {"update_rule": True}, True),
    ([transfer_split(source_description="   ")], {"update_rule": True}, True),
    ([transfer_split(source_description="Wallet")], {"update_rule": True}, False),
    ([split()], {"update_rule": True}, False),
])
def test_only_single_opted_in_statement_choices_are_remembered(client, transfer_setup, splits, flags, imported):
    if not imported:
        transfer_setup["get_transaction"].return_value = {**TRANSACTION_ROW, "import_id": None}
    response = client.post(f"/transactions/{TRANSACTION_ID}/allocations", json={"allocations": splits, **flags})
    assert response.status_code == 201, response.text
    assert response.json()["rule_remembered"] is False
    transfer_setup["remember_preferred"].assert_not_awaited()


def test_transfer_learning_failure_or_unkeyed_row_still_files_transaction(client, transfer_setup, caplog):
    transfer_setup["remember_preferred"].side_effect = [RuntimeError("write failed"), 0]
    for _ in range(2):
        response = client.post(f"/transactions/{TRANSACTION_ID}/allocations",
                               json={"allocations": [transfer_split(source_description="Wallet")],
                                     "update_rule": True})
        assert response.status_code == 201
        assert response.json()["rule_remembered"] is False
    assert "write failed" in caplog.text


def test_saving_choice_is_not_remembered(client, setup):
    setup["get_categories_by_ids"].return_value = [
        {"id": CATEGORY_ID, "name": "My savings", "type": "expense", "entry_type": "saving"},
    ]
    response = client.post(f"/transactions/{TRANSACTION_ID}/allocations",
                           json={"allocations": [split()], "update_rule": True})
    assert response.status_code == 201
    assert response.json()["rule_remembered"] is False
    setup["remember_preferred"].assert_not_awaited()


def test_bulk_only_remembers_eligible_categories_from_mixed_directions(client, setup):
    income_id, income_tx, manual_tx = uuid4(), uuid4(), uuid4()
    setup["get_categories_by_ids"].return_value = [
        {"id": CATEGORY_ID, "name": "My savings", "type": "expense", "entry_type": "saving"},
        {"id": income_id, "name": "Wages", "type": "income", "entry_type": "general"},
    ]
    out, = setup["get_transactions_with_allocated"].return_value
    setup["get_transactions_with_allocated"].return_value = [
        out, {**out, "direction": "in", "id": income_tx},
        {**out, "direction": "in", "id": manual_tx, "import_id": None},
    ]
    response = client.post("/transactions/bulk-allocate", json={
        "allocations": [{"transaction_id": str(TRANSACTION_ID), "category_id": str(CATEGORY_ID)},
                        {"transaction_id": str(income_tx), "category_id": str(income_id)},
                        {"transaction_id": str(manual_tx), "category_id": str(income_id)}],
        "update_rule": True,
    })
    assert response.status_code == 201, response.text
    assert len(response.json()["updated"]) == 3
    assert response.json()["remembered_count"] == 1
    assert setup["remember_preferred"].await_args.kwargs["choice_by_transaction"] == {income_tx: income_id}


def test_omitted_transfer_reason_uses_the_users_default(client, transfer_setup, monkeypatch):
    resolve = AsyncMock(return_value=REASON)
    monkeypatch.setattr("app.api.transactions.get_or_create_transfer_reason", resolve, raising=False)
    response = client.post(f"/transactions/{TRANSACTION_ID}/allocations", json={
        "allocations": [{"kind": "transfer", "source_account_id": str(SOURCE_ACCOUNT), "amount": 1000}],
        "update_rule": True,
    })
    assert response.status_code == 201, response.text
    assert resolve.await_args.kwargs == {"user_id": transfer_setup["user_id"], "name": "Between my accounts"}
    inserted = transfer_setup["insert_allocations"].await_args.kwargs
    assert inserted["transfer_reason_ids"] == [REASON]
    assert inserted["source_account_ids"] == [SOURCE_ACCOUNT]
    assert response.json()["rule_remembered"] is True
