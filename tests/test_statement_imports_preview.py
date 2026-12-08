"""ab-253: GET /statement-imports/{id}/preview - the import's open rows
with category suggestions. Read-only."""

from datetime import date, datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app
from app.services.description_keywords import KeywordContext
from app.services.category_suggestions import Directory

API = "app.api.statement_imports"
IMPORT_ID = uuid4()
GROCERIES = {"id": uuid4(), "name": "Groceries", "type": "expense"}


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


def import_row(status="parsed", provider="M-Pesa"):
    return {"id": IMPORT_ID, "account_id": uuid4(), "account_nickname": "My M-Pesa", "provider": provider,
            "file_name": "statement.pdf", "status": status, "period_start": date(2026, 10, 1),
            "period_end": date(2026, 10, 31), "row_count": 3, "created_at": datetime(2026, 11, 1, tzinfo=timezone.utc)}


def txn(description, *, amount=1000.0, direction="out", allocated=0, category_id=None):
    return {"id": uuid4(), "txn_date": date(2026, 10, 5), "amount": amount, "currency": "KES",
            "direction": direction, "description": description, "is_transfer": False,
            "allocated": allocated, "category_id": category_id}


def directory_row(name, category, pattern):
    return {"merchant_id": uuid4(), "display_name": name, "category_name": category, "direction": "out",
            "key_kind": "name_pattern", "key_value": pattern, "requires_text": False}


def patch_reads(monkeypatch, *, imp=None, rows=(), rules=(), directory=(), categories=(GROCERIES,),
                shared_votes=None, learned_names=None):
    mocks = {
        "get_import_for_preview": AsyncMock(return_value=imp),
        "get_import_rows": AsyncMock(return_value=list(rows)),
        "get_user_rules": AsyncMock(return_value=list(rules)),
        "get_active_import_loans": AsyncMock(return_value=[]),
        "get_directory": AsyncMock(return_value=Directory.from_rows(list(directory), blocked=[])),
        "get_user_categories": AsyncMock(return_value=list(categories)),
        "get_shared_votes": AsyncMock(return_value=dict(shared_votes or {})),
        "get_user_transfer_reasons": AsyncMock(return_value=[]),
        "get_owner": AsyncMock(return_value={}),
        "load_keyword_context": AsyncMock(return_value=KeywordContext()),
        "get_learned_names": AsyncMock(return_value=dict(learned_names or {})),
        "handle_import_by_id": AsyncMock(return_value=None),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(f"{API}.{name}", mock)
    return mocks


def test_preview_requires_auth(client):
    assert client.get(f"/statement-imports/{IMPORT_ID}/preview").status_code == 401


def test_preview_returns_503_when_db_unreachable(client, fake_user):
    assert client.get(f"/statement-imports/{IMPORT_ID}/preview").status_code == 503


def test_preview_returns_404_for_an_unknown_or_foreign_import(client, fake_user, fake_pool, monkeypatch):
    patch_reads(monkeypatch, imp=None)
    response = client.get(f"/statement-imports/{IMPORT_ID}/preview")
    assert response.status_code == 404
    assert response.json()["detail"] == "Statement import not found"


@pytest.mark.parametrize("status", ["pending", "failed"])
def test_preview_returns_409_until_the_import_is_parsed(client, fake_user, fake_pool, monkeypatch, status):
    mocks = patch_reads(monkeypatch, imp=import_row(status=status))
    response = client.get(f"/statement-imports/{IMPORT_ID}/preview")
    assert response.status_code == 409
    mocks["get_import_rows"].assert_not_called()


def test_preview_returns_open_rows_with_suggestions(client, fake_user, fake_pool, monkeypatch):
    naivas = txn("Merchant Payment to 5555555 - NAIVAS WESTLANDS")
    shell = txn("Merchant Payment to 6666666 - SHELL RIRUTA")
    shell2 = txn("Merchant Payment to 6666666 - SHELL RIRUTA", amount=2000.0)
    unknown = txn("Merchant Payment to 7777777 - SOMEONE")
    done = txn("Merchant Payment to 8888888 - DONE LTD", allocated=1000.0, category_id=GROCERIES["id"])
    mocks = patch_reads(
        monkeypatch,
        imp=import_row(),
        rows=[naivas, shell, shell2, unknown, done],
        directory=[directory_row("Naivas", "Groceries", "NAIVAS"), directory_row("Shell", "Fuel", "SHELL")],
    )

    response = client.get(f"/statement-imports/{IMPORT_ID}/preview")

    assert response.status_code == 200
    body = response.json()
    assert body["import"]["id"] == str(IMPORT_ID)
    assert body["import"]["provider"] == "M-Pesa"
    rows = {r["transaction_id"]: r for r in body["rows"]}
    assert str(done["id"]) not in rows
    assert rows[str(naivas["id"])]["suggestion"]["category_id"] == str(GROCERIES["id"])
    assert rows[str(naivas["id"])]["suggestion"]["source"] == "directory"
    assert rows[str(shell["id"])]["suggestion"]["is_new_category"] is True
    assert rows[str(shell["id"])]["group_key"] == rows[str(shell2["id"])]["group_key"]
    assert rows[str(unknown["id"])]["suggestion"] is None
    assert body["summary"] == {"open_rows": 4, "suggested": 3, "new_categories": ["Fuel"],
                               "handled": {"charge": 0, "loan": 0, "transfer": 0, "unmatched_transfer": 0}}

    # rules are fetched once, for the distinct keys only
    mocks["get_user_rules"].assert_awaited_once()
    pairs = mocks["get_user_rules"].call_args.kwargs["pairs"]
    assert sorted(pairs) == [("till", "5555555"), ("till", "6666666"), ("till", "7777777"), ("till", "8888888")]


def test_preview_uses_the_accounts_provider_for_parsing(client, fake_user, fake_pool, monkeypatch):
    row = txn("IB Outgoing Mobile Payments BuyGoods FTX26216ABCDE 9120385")
    patch_reads(monkeypatch, imp=import_row(provider="NCBA Bank"), rows=[row])
    body = client.get(f"/statement-imports/{IMPORT_ID}/preview").json()
    assert body["rows"][0]["display_name"] == "Till 9120385"
    assert body["rows"][0]["key_kind"] == "till"


def test_preview_labels_loan_and_overdraft_rows(client, fake_user, fake_pool, monkeypatch):
    # ab-260
    repay = txn("M-Shwari Loan Repayment")
    payout = txn("M-Shwari Loan Disburse", direction="in")
    draw = txn("OverDraft of Credit Party", direction="in")
    fuel = txn("Merchant Payment Fuliza M-Pesa to 5550001 - SAMPLE FUEL STATION LTD")
    patch_reads(monkeypatch, imp=import_row(), rows=[repay, payout, draw, fuel],
                directory=[directory_row("M-Shwari loan", "Loan Repayment", "M-SHWARI LOAN REPAYMENT")])
    body = client.get(f"/statement-imports/{IMPORT_ID}/preview").json()
    rows = {r["transaction_id"]: r for r in body["rows"]}
    assert rows[str(repay["id"])]["suggestion"]["category_name"] == "Loan Repayment"
    assert rows[str(repay["id"])]["row_kind"] is None
    assert (rows[str(payout["id"])]["row_kind"], rows[str(payout["id"])]["suggestion"]) == ("loan_payout", None)
    assert rows[str(draw["id"])]["row_kind"] == "overdraft_draw"
    assert rows[str(fuel["id"])]["paid_with_overdraft"] is True
    assert rows[str(repay["id"])]["paid_with_overdraft"] is False


def test_preview_returns_generic_500_on_unexpected_error(client, fake_user, fake_pool, monkeypatch):
    patch_reads(monkeypatch, imp=import_row())
    monkeypatch.setattr(f"{API}.get_import_rows", AsyncMock(side_effect=RuntimeError("db exploded")))
    response = client.get(f"/statement-imports/{IMPORT_ID}/preview")
    assert response.status_code == 500
    assert "exploded" not in response.text


def test_preview_reads_rows_by_account_and_period_so_reuploads_still_show(client, fake_user, fake_pool, monkeypatch):
    imp = import_row()
    mocks = patch_reads(monkeypatch, imp=imp)
    client.get(f"/statement-imports/{IMPORT_ID}/preview")
    mocks["get_import_rows"].assert_awaited_once()
    kwargs = mocks["get_import_rows"].call_args.kwargs
    assert kwargs == {"import_id": IMPORT_ID, "account_id": imp["account_id"],
                      "period_start": imp["period_start"], "period_end": imp["period_end"]}



def test_preview_suggests_what_most_users_chose(client, fake_user, fake_pool, monkeypatch):
    row = txn("Merchant Payment to 6123456 - RUBIS ENERGY LTD")
    mocks = patch_reads(
        monkeypatch, imp=import_row(), rows=[row],
        directory=[directory_row("Rubis", "Transport", "RUBIS")],
        shared_votes={("till", "6123456", "out"): [{"category_name": "Groceries", "users": 3}]},
    )
    body = client.get(f"/statement-imports/{IMPORT_ID}/preview").json()
    assert body["rows"][0]["suggestion"]["source"] == "others"
    assert body["rows"][0]["suggestion"]["category_id"] == str(GROCERIES["id"])
    kwargs = mocks["get_shared_votes"].call_args.kwargs
    assert kwargs["name_keys"] == [("name", "RUBIS ENERGY LTD", "out")]
    assert kwargs["number_keys"] == [("till", "6123456", "out")]



# --- preview.csv ----------------------------------------------------------

CSV_URL = f"/statement-imports/{IMPORT_ID}/preview.csv"


def test_csv_requires_auth(client):
    assert client.get(CSV_URL).status_code == 401


def test_csv_returns_503_when_db_unreachable(client, fake_user):
    assert client.get(CSV_URL).status_code == 503


def test_csv_404_and_409_like_the_preview(client, fake_user, fake_pool, monkeypatch):
    patch_reads(monkeypatch, imp=None)
    assert client.get(CSV_URL).status_code == 404
    patch_reads(monkeypatch, imp=import_row(status="pending"))
    assert client.get(CSV_URL).status_code == 409


def test_csv_download_has_every_row_and_a_safe_filename(client, fake_user, fake_pool, monkeypatch):
    imp = {**import_row(), "file_name": "NCBA Oct/2026 \"statement\".pdf"}
    open_row = {**txn("Merchant Payment to 5555555 - NAIVAS WESTLANDS"), "balance_after": 900.0,
                "category_count": 0, "has_uncategorised": False}
    done = {**txn("=SUM(1)", allocated=1000.0, category_id=GROCERIES["id"]), "balance_after": None,
            "category_count": 1, "has_uncategorised": False}
    patch_reads(monkeypatch, imp=imp, rows=[open_row, done],
                directory=[directory_row("Naivas", "Groceries", "NAIVAS")])

    response = client.get(CSV_URL)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == 'attachment; filename="NCBA-Oct-2026-statement-suggestions.csv"'
    lines = response.text.splitlines()
    assert lines[0].startswith("date,description,payee")
    assert len(lines) == 3
    assert "Groceries,no,directory,Naivas," in lines[1]
    assert lines[2].startswith("2026-10-05,'=SUM(1)") and lines[2].endswith(",Groceries")


# --- ab-253 PR 4: names learned from other users' M-Pesa rows ---------------


def test_nameless_till_borrows_a_learned_name(client, fake_pool, fake_user, monkeypatch):
    row = txn("IB Outgoing Mobile Payments BuyGoods FTX26232ABCDE 5551234")
    seen = datetime(2026, 11, 1, tzinfo=timezone.utc)
    mocks = patch_reads(monkeypatch, imp=import_row(provider="NCBA Bank"), rows=[row],
                        directory=[directory_row("Naivas", "Groceries", "NAIVAS")],
                        learned_names={("till", "5551234", "out"): [{"name": "NAIVAS WESTLANDS", "users": 1,
                                                                     "last_seen": seen}]})
    body = client.get(f"/statement-imports/{IMPORT_ID}/preview").json()
    out = body["rows"][0]
    assert out["display_name"] == "NAIVAS WESTLANDS" and out["name_learned"] is True
    assert out["suggestion"]["source"] == "directory" and out["suggestion"]["category_id"] == str(GROCERIES["id"])
    assert mocks["get_learned_names"].call_args.kwargs["numbers"] == [("till", "5551234", "out")]


def test_rows_with_printed_names_never_look_up_learned_names(client, fake_pool, fake_user, monkeypatch):
    mocks = patch_reads(monkeypatch, imp=import_row(), rows=[txn("Merchant Payment to 5551234 - NAIVAS LTD")])
    body = client.get(f"/statement-imports/{IMPORT_ID}/preview").json()
    assert body["rows"][0]["name_learned"] is False
    assert mocks["get_learned_names"].call_args.kwargs["numbers"] == []


def test_csv_payee_uses_the_learned_name(client, fake_pool, fake_user, monkeypatch):
    row = txn("IB Outgoing Mobile Payments BuyGoods FTX26232ABCDE 5551234")
    seen = datetime(2026, 11, 1, tzinfo=timezone.utc)
    patch_reads(monkeypatch, imp=import_row(provider="NCBA Bank"), rows=[row],
                learned_names={("till", "5551234", "out"): [{"name": "MAMA PIMA HARDWARE", "users": 1,
                                                             "last_seen": seen}]})
    text = client.get(f"/statement-imports/{IMPORT_ID}/preview.csv").text
    assert "MAMA PIMA HARDWARE" in text.splitlines()[1]


# --- ab-281: rows handled at import ------------------------------------------

def handled_txn(description, handled_as, reason, *, category_id=None, paired=None):
    return {**txn(description, allocated=1000.0, category_id=category_id), "handled_as": handled_as,
            "handled_reason": reason, "paired_transaction_id": paired, "paired_txn_date": None,
            "paired_account_nickname": "My NCBA" if paired else None}


def test_handled_rows_leave_the_review_and_are_listed_with_why(client, fake_user, fake_pool, monkeypatch):
    charges = {"id": uuid4(), "name": "Bank & mobile charges", "type": "expense"}
    charge = handled_txn("Pay Bill Charge", "charge", "M-Pesa charge", category_id=charges["id"])
    paired = handled_txn("Pay Bill Online to 000000 - NCBA BANK KENYA PLC. Acc. 0", "transfer",
                         "Moved to your My NCBA account", paired=uuid4())
    waiting = handled_txn("Pay Bill Online to 000000 - NCBA BANK KENYA PLC. Acc. 1", "transfer",
                          "Sent to your NCBA Bank account")
    loan = {**handled_txn("OverDraft of Credit Party", "loan", "Fuliza overdraft"), "allocated": 0, "amount": 0.0}
    shop = txn("Merchant Payment to 5555555 - NAIVAS LTD")
    patch_reads(monkeypatch, imp=import_row(), rows=[charge, paired, waiting, loan, shop],
                categories=(GROCERIES, charges))

    body = client.get(f"/statement-imports/{IMPORT_ID}/preview").json()

    assert [r["transaction_id"] for r in body["rows"]] == [str(shop["id"])]
    by_id = {r["transaction_id"]: r for r in body["handled"]}
    assert by_id[str(charge["id"])]["category_name"] == "Bank & mobile charges"
    assert by_id[str(charge["id"])]["reason"] == "M-Pesa charge"
    assert by_id[str(paired["id"])]["paired_account_nickname"] == "My NCBA"
    assert body["summary"]["handled"] == {"charge": 1, "loan": 1, "transfer": 2, "unmatched_transfer": 1}
    assert body["summary"]["open_rows"] == 1


def test_an_unhandled_import_is_handled_when_its_review_opens(client, fake_user, fake_pool, monkeypatch):
    mocks = patch_reads(monkeypatch, imp={**import_row(), "handled_at": None, "reviewed_at": None})
    client.get(f"/statement-imports/{IMPORT_ID}/preview")
    assert mocks["handle_import_by_id"].call_args.kwargs["import_id"] == IMPORT_ID


@pytest.mark.parametrize("field", ["handled_at", "reviewed_at"])
def test_handled_or_reviewed_imports_are_not_handled_again(client, fake_user, fake_pool, monkeypatch, field):
    mocks = patch_reads(monkeypatch, imp={**import_row(), field: datetime(2026, 11, 1, tzinfo=timezone.utc)})
    client.get(f"/statement-imports/{IMPORT_ID}/preview")
    mocks["handle_import_by_id"].assert_not_awaited()


def test_a_handling_failure_still_opens_the_review(client, fake_user, fake_pool, monkeypatch):
    mocks = patch_reads(monkeypatch, imp=import_row(), rows=[txn("Merchant Payment to 5555555 - NAIVAS LTD")])
    mocks["handle_import_by_id"].side_effect = RuntimeError("boom")
    response = client.get(f"/statement-imports/{IMPORT_ID}/preview")
    assert response.status_code == 200 and len(response.json()["rows"]) == 1
