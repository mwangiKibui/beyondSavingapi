from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app
from app.repositories.loans import next_repayment_date

D = date.fromisoformat


@pytest.mark.parametrize("frequency,terms,today,expected", [
    ("daily", {}, "2026-01-12", "2026-01-12"),
    ("daily", {}, "2025-12-01", "2026-01-10"),
    ("weekly", {"weekday": 1}, "2026-01-12", "2026-01-12"),
    ("weekly", {"weekday": 1}, "2026-01-13", "2026-01-19"),
    ("fortnightly", {"weekday": 1}, "2026-01-13", "2026-01-26"),
    ("monthly", {"day": 31}, "2026-02-10", "2026-02-28"),
    ("monthly", {"day": 10}, "2026-12-18", "2027-01-10"),
    ("quarterly", {"day": 8}, "2026-01-15", "2026-04-08"),
    ("quarterly", {"day": 31}, "2026-02-11", "2026-04-30"),
    ("yearly", {"due": D("2024-02-29")}, "2027-03-01", "2028-02-29"),
    ("yearly", {"due": D("2024-02-29")}, "2027-02-01", "2027-02-28"),
    ("once", {"due": D("2026-02-04")}, "2026-02-05", None),
    ("once", {"due": D("2026-02-04")}, "2026-02-04", "2026-02-04"),
    ("weekly", {}, "2026-01-12", None),
    ("monthly", {"day": 7, "ends": D("2026-01-31")}, "2026-01-11", None),
    (None, {}, "2026-01-12", None),
])
def test_next_due(frequency, terms, today, expected):
    result = next_repayment_date(frequency, starts=D("2026-01-10"), today=D(today), **terms)
    assert result == (D(expected) if expected else None)


@pytest.fixture
def api():
    user_id = uuid4()
    pool = AsyncMock()
    app.dependency_overrides[get_pool] = lambda: pool
    app.dependency_overrides[get_current_user_id] = lambda: user_id
    try:
        yield TestClient(app), pool, user_id
    finally:
        app.dependency_overrides.pop(get_pool, None)
        app.dependency_overrides.pop(get_current_user_id, None)


def test_filters_and_owner_scope(api):
    client, pool, user_id = api
    pool.fetch.return_value = []
    response = client.get("/loans?kind=loan&status=paid_off")
    assert response.status_code == 200
    assert response.json() == {"items": []}
    assert pool.fetch.await_args.args[1:] == (user_id, "loan", "paid_off")


@pytest.mark.parametrize("kind,status,balance,percent,due", [
    ("loan", "active", "75.00", "25.00", "2026-01-12"),
    ("loan", "paid_off", "0.00", "100.00", None),
    ("loan", "active", "0.00", "100.00", None),
    ("loan", "closed", "50.00", "50.00", None),
    ("loan", "active", "150.00", "0.00", "2026-01-12"),
    ("overdraft", "active", "40.00", None, "2026-01-12"),
])
def test_returned_balance_progress_and_schedule(api, kind, status, balance, percent, due):
    client, pool, _ = api
    name = None if status == "closed" else "School fees"
    row = dict(id=uuid4(), kind=kind, status=status, name=name, lender_name="Family",
               currency="KES", amount=Decimal("100.00"), balance=Decimal(balance),
               repayment_frequency="weekly", starts_on=D("2026-01-01"), ends_on=None,
               repayment_day_of_month=None, repayment_weekday=1, repayment_date=None, today=D("2026-01-10"))
    row.update(total_to_repay=None, tracking_mode="new", opening_balance=None, opening_balance_date=None, next_payment_on=None,
               payments_remaining=None, instalment=None)
    pool.fetch.return_value = [row]
    response = client.get("/loans")
    assert response.status_code == 200
    overdraft = dict(linked_account_name=None, drawn_month="0.00", repaid_month="0.00", charges_month="0.00",
                     drawn_year="0.00", repaid_year="0.00", charges_year="0.00") if kind == "overdraft" else {}
    assert response.json()["items"] == [dict(
        id=str(row["id"]), kind=kind, status=status, name=name, lender_name="Family",
        **overdraft, currency="KES", amount="100.00", balance=balance, percent_paid_off=percent, next_repayment_date=due,
        total_to_repay=None, tracking_mode="new", opening_balance=None, opening_balance_date=None, next_payment_on=None,
        payments_remaining=None, final_scheduled_payment_date=None, repayment_frequency="weekly", instalment=None,
    )]


@pytest.mark.parametrize("query", ["kind=bank", "status=deleted"])
def test_invalid_filter(api, query):
    client, pool, _ = api
    assert client.get("/loans?" + query).status_code == 422
    pool.fetch.assert_not_awaited()


def test_requires_authenticated_user(api):
    client, _, _ = api
    app.dependency_overrides.pop(get_current_user_id)
    assert client.get("/loans").status_code == 401


def test_database_failures(api):
    client, pool, _ = api
    pool.fetch.side_effect = RuntimeError("database details")
    response = client.get("/loans")
    assert response.status_code == 500
    assert "database details" not in response.text
    app.dependency_overrides[get_pool] = lambda: None
    assert client.get("/loans").status_code == 503


@pytest.mark.parametrize("frequency,anchor,count,today,next_due,last", [
    ("monthly", "2025-01-31", 3, "2025-02-01", "2025-02-28", "2025-03-31"),
    ("monthly", "2025-01-31", 2, "2025-03-01", None, "2025-02-28"),
    ("fortnightly", "2026-01-05", 3, "2026-01-06", "2026-01-19", "2026-02-02"),
    ("quarterly", "2025-01-31", 4, "2025-07-01", "2025-07-31", "2025-10-31"),
    ("yearly", "2024-02-29", 5, "2026-02-28", "2026-02-28", "2028-02-29"),
    ("daily", "2026-02-01", 3, "2026-02-04", None, "2026-02-03"),
    ("weekly", "2026-02-01", None, "2026-02-04", "2026-02-08", None),
    ("once", "2026-02-01", None, "2026-02-02", None, "2026-02-01"),
    (None, None, None, "2026-02-01", None, None),
])
def test_existing_loan_schedule_with_unknown_original(api, frequency, anchor, count, today, next_due, last):
    client, pool, _ = api
    pool.fetch.return_value = [dict(
        id=uuid4(), kind="loan", status="active", name=None, lender_name="Family",
        currency="KES", amount=None, total_to_repay=None, balance=Decimal("100.00"), repayment_frequency=frequency,
        starts_on=D("2025-01-01"), ends_on=None, repayment_day_of_month=None, repayment_weekday=None,
        repayment_date=None, today=D(today), tracking_mode="existing", opening_balance=Decimal("120.00"),
        opening_balance_date=D("2025-01-01"), next_payment_on=D(anchor) if anchor else None, payments_remaining=count, instalment=None,
    )]
    item = client.get("/loans").json()["items"][0]
    assert item["amount"] is None and item["percent_paid_off"] is None
    assert item["balance"] == "100.00" and item["opening_balance"] == "120.00"
    assert item["next_repayment_date"] == next_due
    assert item["final_scheduled_payment_date"] == last
    assert item["payments_remaining"] == count and item["status"] == "active"
