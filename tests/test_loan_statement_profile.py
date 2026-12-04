import json
from pathlib import Path

import pytest

from app.parsers.base import derive_opening_balance
from app.parsers.profiles.guess import _grid_guess
from app.parsers.profiles.reader import read_statement
from app.parsers.profiles.schema import InvalidStatementProfile, validate_profile
from app.parsers.profiles.tabular import load_grid
from app.services.statement_layouts import check_layout

SAMPLE = Path(__file__).parent / "fixtures/statements/sample_lender"
CONTENT = (SAMPLE / "loan.csv").read_bytes()


def profile():
    return json.loads((SAMPLE / "profile.json").read_text())


def test_loan_profile_reconciles_principal_and_keeps_full_payment_and_interest():
    layout = validate_profile(profile())
    assert layout.is_loan
    result = read_statement(CONTENT, layout, default_currency="KES")
    assert result.check.passed
    assert derive_opening_balance(result.transactions)[0] == result.opening_balance == 0
    assert [(t["direction"], t["amount"], t["principal"], t["interest"], t["balance_owed"])
            for t in result.transactions] == [
        ("in", 10000, -10000, None, 10000), ("out", 1625, 1500, 125, 8500),
        ("out", 75, None, 75, 8500), ("out", 1900, 1800, 100, 6700),
    ]
    checked = check_layout(CONTENT, layout, currency="KES")
    assert checked.usable and checked.rows[1]["interest"] == 125
    assert checked.rows[1]["balance_owed"] == 8500
    followup = read_statement((SAMPLE / "december.csv").read_bytes(), layout, default_currency="KES")
    assert followup.check.passed
    duplicate, new = followup.transactions
    assert duplicate["dedupe_hash"] == result.transactions[-1]["dedupe_hash"]
    assert new["dedupe_hash"] not in {row["dedupe_hash"] for row in result.transactions}
    assert (new["principal"], new["interest"], new["balance_owed"]) == (700, 25, 6000)


def test_mismatched_owed_balance_fails_at_the_row():
    result = read_statement(CONTENT.replace(b"6700.00", b"6600.00"), validate_profile(profile()), default_currency="KES")
    assert not result.check.passed and result.check.failing_rows == [3]


def test_guess_recognizes_a_lenders_columns():
    mapping, _ = _grid_guess(load_grid(CONTENT, "csv"), "csv")
    assert validate_profile(mapping).is_loan


@pytest.mark.parametrize("extra", ["interest", "signed_amount", "balance"])
def test_conflicting_loan_roles_are_rejected(extra):
    mapping = profile()
    mapping["table"]["columns"].append({"header": "Other", "role": extra})
    with pytest.raises(InvalidStatementProfile):
        validate_profile(mapping)


def test_cash_guess_preserves_interest_rates_and_auxiliary_loan_headings():
    from app.parsers.profiles.guess import _assign_roles

    headings = ["Date", "Details", "Debit", "Credit", "Balance", "Interest rate", "Principal balance", "Interest"]
    assert _assign_roles(headings) == ["date", "description", "money_out", "money_in", "balance", "ignore", "ignore", "ignore"]


def test_lender_reverse_signs_and_repeated_reference():
    mapping = profile()
    mapping["loan_positive_is"] = "advance"
    body = b"""Date,Description,Reference,Principal,Interest,Balance Owed
2026-10-01,Advance,Agreement,1000,,1000
2026-10-02,Payment,Agreement,-50,-10,950
2026-10-03,Payment,Agreement,-55,-5,895
"""
    result = read_statement(body, validate_profile(mapping), default_currency="KES")
    assert result.check.passed and result.opening_balance == 0
    advances, first, second = result.transactions
    assert advances["direction"] == "in" and first["amount"] == second["amount"] == 60
    assert first["principal"] == 50 and second["interest"] == 5
    assert first["dedupe_hash"] != second["dedupe_hash"]


@pytest.mark.parametrize("kind", ["xlsx", "pdf"])
def test_same_lender_layout_reads_native_spreadsheet_cells_and_pdf_columns(kind):
    import csv
    from io import BytesIO

    from openpyxl import Workbook
    from reportlab.pdfgen.canvas import Canvas

    grid = list(csv.reader(CONTENT.decode().splitlines()))
    mapping = profile()
    mapping["file_type"] = kind
    buffer = BytesIO()
    if kind == "xlsx":
        book = Workbook()
        book.active.append(grid[0])
        for row in grid[1:]:
            book.active.append(row[:3] + [float(v) if v else None for v in row[3:]])
        book.save(buffer)
    else:
        mapping["table"]["column_bounds"] = "header_gaps"
        page = Canvas(buffer, pagesize=(720, 720))
        for i, row in enumerate(grid):
            for left, value in zip((20, 130, 295, 405, 500, 595), row, strict=True):
                page.drawString(left, 650 - 24 * i, value)
        page.save()
    result = read_statement(buffer.getvalue(), validate_profile(mapping), default_currency="KES")
    assert result.check.passed
    assert result.transactions[-1]["balance_owed"] == 6700
    assert result.transactions[-1]["interest"] == 100


def test_default_loan_sign_preserves_saved_cash_layouts():
    from app.parsers.profiles.builtin import load_builtin_profiles

    cash = validate_profile(load_builtin_profiles()[0].profile)
    assert "loan_positive_is" not in cash.model_dump(mode="json")
    advance = validate_profile({**profile(), "loan_positive_is": "advance"})
    assert validate_profile(advance.model_dump(mode="json")).loan_positive_is == "advance"
