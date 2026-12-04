from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app

USER = uuid4()
BASIC = {"name": "School loan", "lender_other": "Village Chama", "amount": "5000.00"}


class Connection:
    def __init__(self):
        self.user_id = USER
        self.account_id = uuid4()
        self.sub_ledger_id = uuid4()
        self.institution_id = uuid4()
        self.ledger_id = uuid4()
        self.writes = []
        self.fail_insert = False
        self.has_fuliza = False
        self.account_type = "mobile_money"
        self.account_provider = "M-Pesa"

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        try:
            yield
        except BaseException:
            self.writes.clear()
            raise

    async def execute(self, sql, user):
        assert "FOR NO KEY UPDATE" in sql and user == self.user_id

    async def fetchval(self, sql, *args):
        if "WHERE linked_sub_ledger_id" in sql:
            return any(kind == "loan" and values[-1] == args[0] for kind, values in self.writes)
        if "FROM loans l" in sql:
            return self.has_fuliza
        if "FROM institutions" in sql:
            return "Equity" if args[0] == self.institution_id else None
        if "INSERT INTO accounts" in sql:
            self.writes.append(("ledger", args))
            return self.ledger_id
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        if "FROM accounts" in sql:
            user, account, sub_ledger = args
            if user != self.user_id or (account and account != self.account_id):
                return None
            if sub_ledger and sub_ledger != self.sub_ledger_id:
                return None
            return {"id": self.account_id, "currency": "USD",
                    "account_type": self.account_type, "provider": self.account_provider}
        if "INSERT INTO loans_all" in sql:
            if self.fail_insert:
                raise RuntimeError("underlying database failure")
            self.writes.append(("loan", args))
            user, kind, name, institution, other, currency, amount, *rest = args
            return {
                "id": uuid4(), "kind": kind, "name": name, "institution_id": institution,
                "lender_other": other, "currency": currency, "amount": amount, "status": "active",
                "total_to_repay": rest[-9], "instalment": rest[2],
                "tracking_mode": rest[-8], "opening_balance": rest[-7], "opening_balance_date": rest[-6],
                "next_payment_on": rest[-5], "payments_remaining": rest[-4], "repayment_frequency": rest[3],
                "ledger_account_id": rest[-3], "linked_account_id": rest[-2], "linked_sub_ledger_id": rest[-1],
            }
        raise AssertionError(sql)


@pytest.fixture
def client_db():
    db = Connection()
    app.dependency_overrides[get_pool] = lambda: db
    app.dependency_overrides[get_current_user_id] = lambda: USER
    try:
        yield TestClient(app), db
    finally:
        app.dependency_overrides.pop(get_pool)
        app.dependency_overrides.pop(get_current_user_id, None)


def test_standalone_loan_creates_a_debt_ledger(client_db):
    client, db = client_db
    r = client.post("/loans", json=BASIC)
    assert r.status_code == 201, r.text
    assert r.json()["ledger_account_id"] == str(db.ledger_id)
    assert r.json()["status"] == "active"
    assert r.json()["currency"] == "KES"
    assert [kind for kind, args in db.writes] == ["ledger", "loan"]
    assert "loan" in db.writes[0][1]


def test_sub_ledger_link_uses_its_owner_and_currency(client_db):
    client, db = client_db
    r = client.post("/loans", json={
        **BASIC, "lender_other": None, "institution_id": str(db.institution_id),
        "linked_sub_ledger_id": str(db.sub_ledger_id),
    })
    assert r.status_code == 201, r.text
    assert r.json()["linked_account_id"] == str(db.account_id)
    assert r.json()["linked_sub_ledger_id"] == str(db.sub_ledger_id)
    assert r.json()["ledger_account_id"] is None
    assert r.json()["currency"] == "USD"
    assert len(db.writes) == 1


@pytest.mark.parametrize("extra", [
    {"lender_other": " "}, {"total_to_repay": 0}, {"kind": "overdraft", "total_to_repay": 99},
    {"name": "a" * 101}, {"institution_id": str(uuid4())},
    {"amount": "-1"}, {"amount": "0.001"}, {"amount": "10000000000000000"},
    {"repayment_day_of_month": 10}, {"repayment_frequency": "weekly", "repayment_day_of_month": 10},
    {"repayment_frequency": "monthly", "repayment_day_of_month": 32},
    {"interest_method": "reducing"}, {"starts_on": "2026-12-04", "ends_on": "2026-01-01"},
    {"ledger_account_id": str(uuid4())},
])
def test_invalid_loan_does_not_write(client_db, extra):
    client, db = client_db
    assert client.post("/loans", json={**BASIC, **extra}).status_code == 422
    assert not db.writes


def test_unavailable_link_or_currency_mismatch(client_db):
    client, db = client_db
    for extra, expected in [
        ({"linked_account_id": str(uuid4())}, 404),
        ({"linked_account_id": str(db.account_id), "linked_sub_ledger_id": str(uuid4())}, 404),
        ({"lender_other": None, "institution_id": str(uuid4())}, 404),
        ({"linked_account_id": str(db.account_id), "currency": "KES"}, 422),
    ]:
        assert client.post("/loans", json={**BASIC, **extra}).status_code == expected
    assert not db.writes


def test_failed_loan_insert_rolls_back_new_ledger(client_db):
    client, db = client_db
    db.fail_insert = True
    r = client.post("/loans", json=BASIC)
    assert r.status_code == 500
    assert "underlying" not in r.text
    assert not db.writes


def test_login_required(client_db):
    client, db = client_db
    app.dependency_overrides.pop(get_current_user_id)
    assert client.post("/loans", json=BASIC).status_code == 401


def test_account_limit_applies_only_to_new_ledgers(client_db, limits):
    client, db = client_db
    limits(1, used=1)
    assert client.post("/loans", json=BASIC).status_code == 429
    assert not db.writes
    assert client.post("/loans", json={**BASIC, "linked_account_id": str(db.account_id)}).status_code == 201


def test_overdraft_gets_its_own_debt_ledger(client_db):
    client, db = client_db
    r = client.post("/loans", json={**BASIC, "kind": "overdraft"})
    assert r.status_code == 201
    assert r.json()["kind"] == "overdraft"
    assert "overdraft" in db.writes[0][1]


def test_pool_unavailable(client_db):
    client, _ = client_db
    app.dependency_overrides[get_pool] = lambda: None
    assert client.post("/loans", json=BASIC).status_code == 503


@pytest.mark.parametrize("name_field", [{}, {"name": None}, {"name": ""}, {"name": "   "}])
def test_standalone_loan_without_custom_name(client_db, name_field):
    client, db = client_db
    result = client.post("/loans", json={"lender_other": "Village Chama", "amount": "5000.00", **name_field})
    assert result.status_code == 201, result.text
    assert result.json()["name"] is None
    assert db.writes[0][1][1] == "Village Chama · KES 5,000.00"


def test_existing_loan_without_original_amount_uses_opening_balance(client_db):
    client, db = client_db
    result = client.post("/loans", json={
        "lender_other": "Chama", "tracking_mode": "existing", "opening_balance": "500.00",
        "opening_balance_date": "2026-01-01", "next_payment_on": "2026-01-31",
        "repayment_frequency": "monthly", "payments_remaining": 3,
    })
    assert result.status_code == 201, result.text
    assert result.json()["amount"] is None
    assert result.json()["opening_balance"] == "500.00"
    assert result.json()["final_scheduled_payment_date"] == "2026-03-31"
    assert "Chama · KES 500.00" in db.writes[0][1]


@pytest.mark.parametrize("terms", [
    {"tracking_mode": "existing", "opening_balance": 100},
    {"tracking_mode": "existing", "opening_balance_date": "2025-01-01"},
    {"tracking_mode": "existing", "opening_balance": 0, "opening_balance_date": "2026-01-31"},
    {"opening_balance": 100, "opening_balance_date": "2026-01-31"},
    {"payments_remaining": 0}, {"payments_remaining": 2}, {"next_payment_on": "2026-01-01"},
    {"next_payment_on": "2026-02-01", "payments_remaining": 1201, "repayment_frequency": "monthly"},
    {"next_payment_on": "2026-02-01", "payments_remaining": 2, "repayment_frequency": "once"},
])
def test_incomplete_balance_or_schedule_is_rejected(client_db, terms):
    client, db = client_db
    assert client.post("/loans", json={**BASIC, **terms}).status_code == 422
    assert not db.writes


@pytest.mark.parametrize("schedule", [{"repayment_frequency": "once"}, {"instalment": "200.00"}])
def test_contractual_total_stays_separate_from_principal_without_a_schedule_date(client_db, schedule):
    client, _ = client_db
    result = client.post("/loans", json={**BASIC, "total_to_repay": "5500.50", **schedule})
    assert result.status_code == 201, result.text
    body = result.json()
    assert body["amount"] == "5000.00" and body["total_to_repay"] == "5500.50"
    assert body["instalment"] == schedule.get("instalment")
    assert body["final_scheduled_payment_date"] is None


@pytest.mark.parametrize("used", ["0.00", "125.30"])
def test_linked_overdraft_accepts_dated_amount_used_without_posting_to_cash(client_db, used):
    client, db = client_db
    result = client.post("/loans", json={
        "kind": "overdraft", "lender_other": "Fuliza", "linked_account_id": str(db.account_id),
        "amount": "5000.00", "tracking_mode": "existing", "opening_balance": used,
        "opening_balance_date": "2026-12-01",
    })
    assert result.status_code == 201, result.text
    assert result.json()["opening_balance"] == used
    assert result.json()["linked_account_id"] == str(db.account_id)
    assert [kind for kind, _args in db.writes] == ["loan"]


@pytest.mark.parametrize("provider", ["Fuliza M-Pesa", "Fuliza MPesa"])
def test_cannot_create_two_active_fuliza_facilities_for_one_account(client_db, provider):
    client, db = client_db
    db.has_fuliza = True
    result = client.post("/loans", json={
        "kind": "overdraft", "lender_other": provider, "linked_account_id": str(db.account_id), "amount": 300,
    })
    assert result.status_code == 409
    assert not db.writes


@pytest.mark.parametrize("account_type,provider", [("mobile_money", "Airtel Money"), ("bank", "M-Pesa")])
def test_linked_fuliza_requires_mpesa_account(client_db, account_type, provider):
    client, db = client_db
    db.account_type, db.account_provider = account_type, provider
    result = client.post("/loans", json={
        "kind": "overdraft", "lender_other": "Fuliza", "linked_account_id": str(db.account_id), "amount": 300,
    })
    assert result.status_code == 422
    assert not db.writes


def test_second_loan_for_an_already_tracked_section_is_rejected(client_db):
    client, db = client_db
    payload = {**BASIC, "linked_sub_ledger_id": str(db.sub_ledger_id)}
    assert client.post("/loans", json=payload).status_code == 201
    assert client.post("/loans", json=payload).status_code == 409
