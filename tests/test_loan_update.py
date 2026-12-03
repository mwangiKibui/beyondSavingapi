from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app


class LoanDB:
    def __init__(self):
        self.user = uuid4()
        self.institution = uuid4()
        self.loan = {
            "id": uuid4(), "name": "School fees", "kind": "loan", "currency": "KES",
            "status": "active", "amount": Decimal("4500"), "total_to_repay": None, "lender_other": "Chama",
            "institution_id": None, "ledger_account_id": uuid4(), "linked_account_id": None,
            "tracking_mode": "new", "opening_balance": None, "opening_balance_date": None,
            "next_payment_on": None, "payments_remaining": None, "linked_sub_ledger_id": None, "starts_on": date(2026, 1, 1), "repayment_frequency": "monthly",
            "repayment_day_of_month": 15, "repayment_weekday": None, "repayment_date": None,
            "instalment": Decimal("550"), "ends_on": None, "interest_rate": None, "interest_method": None,
        }
        self.ledger_updates = []
        self.locked = False
        self.fail = False

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        saved = self.loan.copy()
        try:
            yield
        except BaseException:
            self.loan = saved
            raise
        finally:
            self.locked = False

    async def fetchrow(self, sql, *args):
        assert "user_id" in sql
        if args[:2] != (self.loan["id"], self.user):
            return None
        assert "FROM loans " in sql
        self.locked = "FOR UPDATE" in sql
        return self.loan.copy()

    async def fetchval(self, sql, institution):
        assert "FROM institutions" in sql
        return "Equity Bank" if institution == self.institution else None

    async def execute(self, sql, *args):
        if "UPDATE accounts" in sql:
            assert self.locked
            if self.fail:
                raise RuntimeError("database internal error")
            self.ledger_updates.append(args)
        else:
            assert "UPDATE loans" in sql and self.locked
            fields = sql.split(" SET ")[1].split(" WHERE ")[0].split(", ")
            for field in fields:
                column, expr = field.split(" = ")
                if column != "updated_at":
                    self.loan[column] = args[int(expr.strip("$")) - 1]


@pytest.fixture
def resource():
    db = LoanDB()
    app.dependency_overrides[get_pool] = lambda: db
    app.dependency_overrides[get_current_user_id] = lambda: db.user
    try:
        yield TestClient(app), db, f"/loans/{db.loan['id']}"
    finally:
        app.dependency_overrides.pop(get_pool, None)
        app.dependency_overrides.pop(get_current_user_id, None)


def test_get_edit_terms(resource):
    client, db, path = resource
    result = client.get(path)
    assert result.status_code == 200, result.text
    assert result.json()["repayment_day_of_month"] == 15
    assert result.json()["ledger_account_id"] == str(db.loan["ledger_account_id"])


@pytest.mark.parametrize("status", ["paid_off", "closed", "active"])
def test_patch_status_only_keeps_terms_and_ledger(resource, status):
    client, db, path = resource
    result = client.patch(path, json={"status": status})
    assert result.status_code == 200, result.text
    assert result.json()["status"] == status
    assert result.json()["amount"] == "4500"
    assert db.ledger_updates == []


def test_change_schedule_and_lender(resource):
    client, db, path = resource
    result = client.patch(path, json={
        "name": "  Family loan  ", "lender_other": None, "institution_id": str(db.institution),
        "repayment_frequency": "weekly", "repayment_weekday": 3, "repayment_day_of_month": None,
    })
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["name"] == "Family loan"
    assert body["institution_id"] == str(db.institution)
    assert body["repayment_weekday"] == 3
    assert body["repayment_day_of_month"] is None
    assert len(db.ledger_updates) == 1
    assert db.loan["ledger_account_id"] in db.ledger_updates[0]
    assert "Equity Bank" in db.ledger_updates[0]


def test_linked_loan_never_updates_cash_account(resource):
    client, db, path = resource
    db.loan.update(ledger_account_id=None, linked_account_id=uuid4())
    result = client.patch(path, json={"name": "New name", "lender_other": "New lender"})
    assert result.status_code == 200
    assert db.ledger_updates == []


@pytest.mark.parametrize("fields", [
    {}, {"currency": "USD"}, {"ledger_account_id": str(uuid4())}, {"status": None}, {"status": "oops"},
    {"amount": None}, {"amount": 0}, {"lender_other": None}, {"name": "a" * 101},
    {"repayment_frequency": "weekly"}, {"ends_on": "2025-12-01"}, {"interest_method": "flat"},
])
def test_invalid_change_preserves_record(resource, fields):
    client, db, path = resource
    before = db.loan.copy()
    assert client.patch(path, json=fields).status_code == 422
    assert db.loan == before


def test_retired_lender_can_be_kept_but_new_unavailable_one_is_rejected(resource):
    client, db, path = resource
    db.loan.update(institution_id=uuid4(), lender_other=None)
    assert client.patch(path, json={"name": "Renamed"}).status_code == 200
    assert client.patch(path, json={"institution_id": str(uuid4())}).status_code == 404


def test_owner_scope_and_authentication(resource):
    client, _, path = resource
    app.dependency_overrides[get_current_user_id] = lambda: uuid4()
    assert client.get(path).status_code == 404
    assert client.patch(path, json={"status": "closed"}).status_code == 404
    app.dependency_overrides.pop(get_current_user_id)
    assert client.get(path).status_code == 401
    assert client.patch(path, json={"status": "closed"}).status_code == 401


def test_write_failure_rolls_back(resource):
    client, db, path = resource
    db.fail = True
    result = client.patch(path, json={"name": "Another name"})
    assert result.status_code == 500
    assert "database internal error" not in result.text
    assert db.loan["name"] == "School fees"

@pytest.mark.parametrize("empty_name", [None, "  "])
def test_clear_name_and_refresh_ledger_with_current_terms(resource, empty_name):
    client, db, path = resource
    result = client.patch(path, json={"name": empty_name})
    assert result.status_code == 200, result.text
    assert result.json()["name"] is None
    assert client.get(path).json()["name"] is None
    assert "Chama · KES 4,500.00" in db.ledger_updates[-1]
    assert client.patch(path, json={"amount": "2400.25"}).status_code == 200
    assert "Chama · KES 2,400.25" in db.ledger_updates[-1]
    assert client.patch(path, json={"institution_id": str(db.institution), "lender_other": None}).status_code == 200
    assert "Equity Bank · KES 2,400.25" in db.ledger_updates[-1]
    assert client.patch(path, json={"amount": 100}).status_code == 200
    assert "Equity Bank · KES 100.00" in db.ledger_updates[-1]
    assert client.patch(path, json={"name": "New custom name"}).status_code == 200
    assert "New custom name" in db.ledger_updates[-1]


def test_keep_custom_name_when_changing_amount_and_lender(resource):
    client, db, path = resource
    result = client.patch(path, json={"amount": 16000, "lender_other": "Another lender"})
    assert result.status_code == 200
    assert result.json()["name"] == "School fees"
    assert "School fees" in db.ledger_updates[-1]


def test_patch_existing_terms_preserves_unknown_original_and_schedule(resource):
    client, db, path = resource
    result = client.patch(path, json={
        "tracking_mode": "existing", "amount": None, "opening_balance": "300.00",
        "opening_balance_date": "2026-04-30", "next_payment_on": "2026-05-31", "payments_remaining": 4,
    })
    assert result.status_code == 200, result.text
    assert result.json()["final_scheduled_payment_date"] == "2026-08-31"
    result = client.patch(path, json={"status": "paid_off"})
    assert result.status_code == 200 and result.json()["amount"] is None
    assert client.get(path).json()["payments_remaining"] == 4


def test_existing_overdraft_retains_its_limit(resource):
    client, db, path = resource
    db.loan["kind"] = "overdraft"
    result = client.patch(path, json={
        "tracking_mode": "existing", "opening_balance": 800, "opening_balance_date": "2026-04-30",
    })
    assert result.status_code == 200 and result.json()["amount"] == "4500"
    assert client.patch(path, json={"amount": None}).status_code == 422


def test_edit_read_and_clear_contractual_total_without_altering_principal(resource):
    client, db, path = resource
    response = client.patch(path, json={"total_to_repay": "5000.55"})
    assert response.status_code == 200, response.text
    assert response.json()["amount"] == "4500"
    assert client.get(path).json()["total_to_repay"] == "5000.55"
    assert client.patch(path, json={"status": "closed"}).json()["total_to_repay"] == "5000.55"
    assert client.patch(path, json={"total_to_repay": None}).json()["total_to_repay"] is None
    assert db.ledger_updates == []
