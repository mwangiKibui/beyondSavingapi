"""Budget Plans Summary and its CSV and PDF exports."""

import csv
import io
import logging
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def fake_pool():
    app.dependency_overrides[get_pool] = lambda: object()
    yield
    app.dependency_overrides.pop(get_pool, None)


@pytest.fixture
def fake_user():
    user_id = uuid4()
    app.dependency_overrides[get_current_user_id] = lambda: user_id
    yield user_id
    app.dependency_overrides.pop(get_current_user_id, None)


def _plans():
    return [{
        "id": uuid4(),
        "first_day": date(2026, 9, 1),
        "last_day": date(2026, 9, 30),
        "currency": "KES",
        "planned_money_in": Decimal("15000.00"),
        "planned_money_out": Decimal("5000.00"),
        "actual_money_in": Decimal("12000.00"),
        "actual_money_out": Decimal("4200.00"),
    }]


def test_budget_plans_summary_returns_the_same_data_as_exports(client, fake_user, fake_pool, monkeypatch):
    monkeypatch.setattr("app.api.reports.get_budget_plans_report", AsyncMock(return_value=_plans()))

    response = client.get("/reports/budget-plans")

    assert response.status_code == 200
    row, = response.json()
    assert row["first_day"] == "2026-09-01"
    assert row["last_day"] == "2026-09-30"
    assert row["planned_money_out"] == "5000.00"
    assert row["actual_money_out"] == "4200.00"


# --- CSV -------------------------------------------------------------------


def test_export_budget_plans_csv_requires_auth(client):
    response = client.get("/reports/budget-plans/export.csv")
    assert response.status_code == 401


def test_export_budget_plans_csv_returns_503_when_db_unreachable(client, fake_user):
    response = client.get("/reports/budget-plans/export.csv")
    assert response.status_code == 503


def test_export_budget_plans_csv_success_shape_and_rows(client, fake_user, fake_pool, monkeypatch):
    monkeypatch.setattr("app.api.reports.get_budget_plans_report", AsyncMock(return_value=_plans()))

    response = client.get("/reports/budget-plans/export.csv")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == 'attachment; filename="budget-plans.csv"'

    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows == [
        ["Window", "Planned Money In", "Planned Money Out", "Actual Money In", "Actual Money Out"],
        ["2026-09-01 - 2026-09-30", "15000.00", "5000.00", "12000.00", "4200.00"],
    ]


def test_export_budget_plans_csv_forwards_from_to_filters(client, fake_user, fake_pool, monkeypatch):
    mock = AsyncMock(return_value=[])
    monkeypatch.setattr("app.api.reports.get_budget_plans_report", mock)

    response = client.get(
        "/reports/budget-plans/export.csv", params={"from": "2026-09-01", "to": "2026-09-30"}
    )

    assert response.status_code == 200
    _, kwargs = mock.call_args
    assert str(kwargs["from_date"]) == "2026-09-01"
    assert str(kwargs["to_date"]) == "2026-09-30"
    assert kwargs["user_id"] == fake_user


def test_export_budget_plans_csv_logs_and_returns_generic_500_on_unexpected_error(
    client, fake_user, fake_pool, monkeypatch, caplog
):
    monkeypatch.setattr(
        "app.api.reports.get_budget_plans_report", AsyncMock(side_effect=RuntimeError("connection reset, secret=xyz"))
    )

    with caplog.at_level(logging.ERROR):
        response = client.get("/reports/budget-plans/export.csv")

    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "Something went wrong. Please try again."
    assert "secret=xyz" not in body["detail"]


# --- PDF -------------------------------------------------------------------


def test_export_budget_plans_pdf_requires_auth(client):
    response = client.get("/reports/budget-plans/export.pdf")
    assert response.status_code == 401


def test_export_budget_plans_pdf_returns_503_when_db_unreachable(client, fake_user):
    response = client.get("/reports/budget-plans/export.pdf")
    assert response.status_code == 503


def test_export_budget_plans_pdf_success_returns_valid_pdf_bytes(client, fake_user, fake_pool, monkeypatch):
    monkeypatch.setattr("app.api.reports.get_budget_plans_report", AsyncMock(return_value=_plans()))

    response = client.get("/reports/budget-plans/export.pdf")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/pdf")
    assert response.headers["content-disposition"] == 'attachment; filename="budget-plans.pdf"'
    assert response.content.startswith(b"%PDF")


def test_export_budget_plans_pdf_with_no_matching_rows_still_renders(client, fake_user, fake_pool, monkeypatch):
    monkeypatch.setattr("app.api.reports.get_budget_plans_report", AsyncMock(return_value=[]))

    response = client.get("/reports/budget-plans/export.pdf")

    assert response.status_code == 200
    assert response.content.startswith(b"%PDF")


def test_export_budget_plans_pdf_logs_and_returns_generic_500_on_unexpected_error(
    client, fake_user, fake_pool, monkeypatch, caplog
):
    monkeypatch.setattr(
        "app.api.reports.get_budget_plans_report", AsyncMock(side_effect=RuntimeError("connection reset, secret=xyz"))
    )

    with caplog.at_level(logging.ERROR):
        response = client.get("/reports/budget-plans/export.pdf")

    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "Something went wrong. Please try again."
    assert "secret=xyz" not in body["detail"]
