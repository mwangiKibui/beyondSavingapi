from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app
from app.repositories.loan_activity import projected_end


@pytest.fixture
def api(monkeypatch):
    user_id = uuid4()
    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value = MagicMock()
    activity = AsyncMock()
    monkeypatch.setattr("app.api.loans.get_loan_activity", activity)
    app.dependency_overrides[get_pool] = lambda: pool
    app.dependency_overrides[get_current_user_id] = lambda: user_id
    try:
        yield TestClient(app), activity, user_id
    finally:
        app.dependency_overrides.pop(get_pool, None)
        app.dependency_overrides.pop(get_current_user_id, None)


def test_activity_endpoint(api):
    client, activity, user = api
    loan_id, transaction = uuid4(), uuid4()
    activity.return_value = {
        "items": [{"transaction_id": transaction, "txn_date": date(2027, 1, 10), "description": "Payment",
                   "direction": "out", "kind": "repayment", "amount": Decimal("5000.00"), "currency": "KES"}],
        "total": 4, "interest_paid": None, "projected_end_date": date(2027, 12, 10),
    }
    res = client.get(f"/loans/{loan_id}/activity?limit=1&offset=2")
    assert res.status_code == 200
    assert res.json() == {
        "items": [{"transaction_id": str(transaction), "txn_date": "2027-01-10", "description": "Payment",
                   "direction": "out", "kind": "repayment", "amount": "5000.00", "currency": "KES",
                   "principal": None, "interest": None, "balance_owed": None}],
        "total": 4, "interest_paid": None, "projected_end_date": "2027-12-10",
    }
    assert activity.await_args.kwargs == {"user_id": user, "loan_id": loan_id, "limit": 1, "offset": 2}


def test_activity_not_found_and_database_errors(api):
    client, activity, _ = api
    url = f"/loans/{uuid4()}/activity"
    activity.return_value = None
    assert client.get(url).status_code == 404
    activity.side_effect = RuntimeError("private detail")
    response = client.get(url)
    assert response.status_code == 500 and "private detail" not in response.text
    app.dependency_overrides[get_pool] = lambda: None
    assert client.get(url).status_code == 503


def test_activity_pagination_and_authentication(api):
    client, activity, _ = api
    url = f"/loans/{uuid4()}/activity"
    for query in ("?limit=0", "?limit=101", "?offset=-1"):
        assert client.get(url + query).status_code == 422
    app.dependency_overrides.pop(get_current_user_id)
    assert client.get(url).status_code == 401
    activity.assert_not_awaited()


@pytest.mark.parametrize("overrides, expected", [
    ({}, "2027-04-30"),  # Three more payments from a February due date, original day 31.
    ({"final_scheduled_payment_date": date(2027, 1, 1)}, None),
    ({"balance": Decimal("200")}, "2027-03-31"),
    ({"ends_on": date(2027, 10, 1)}, "2027-10-01"),
    ({"final_scheduled_payment_date": date(2027, 7, 4)}, "2027-07-04"),
    ({"total_to_repay": None, "interest_rate": Decimal(0)}, "2027-04-30"),
    ({"total_to_repay": None}, None),
    ({"next_repayment_date": None}, None),
    ({"instalment": None}, None),
    ({"status": "paid_off"}, None),
    ({"balance": Decimal("9999999999999999.99"), "instalment": Decimal(".01")}, None),
])
def test_payoff_projection(overrides, expected):
    loan = dict(status="active", today=date(2027, 2, 1), balance=Decimal("200.01"), ends_on=None, final_scheduled_payment_date=None,
                next_payment_on=date(2027, 1, 31), next_repayment_date=date(2027, 2, 28), instalment=Decimal("100"),
                repayment_frequency="monthly", total_to_repay=Decimal("400"), interest_rate=None)
    projection = projected_end({**loan, **overrides})
    assert projection == (date.fromisoformat(expected) if expected else None)
