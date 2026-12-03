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
            return {"id": self.account_id, "currency": "USD"}
        if "INSERT INTO loans_all" in sql:
            if self.fail_insert:
                raise RuntimeError("underlying database failure")
            self.writes.append(("loan", args))
            user, kind, name, institution, other, currency, amount, *rest = args
            return {
                "id": uuid4(), "kind": kind, "name": name, "institution_id": institution,
                "lender_other": other, "currency": currency, "amount": amount, "status": "active",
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
    {"lender_other": " "}, {"name": "a" * 101}, {"institution_id": str(uuid4())},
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
