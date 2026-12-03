"""ab-168 / ab-169: allocation progress per statement, closing and reopening
its period, and the 409 on every write dated in a closed period.

Repositories are mocked; the closed-period lookups answer through the
conftest closed_periods fixture."""

import inspect
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.services.category_applies as applies
import app.services.import_confirm as confirm
import app.services.import_handling as handling
import app.services.transaction_delete as txn_delete
from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app
from app.repositories import closed_periods as closed_repo
from app.repositories import row_handling, statement_imports, transactions
from app.services.category_applies import ApplyGroup
from app.services.closed_periods import CLOSED_PERIOD, PeriodClosed

TXN, IMPORT, ACCOUNT = uuid4(), uuid4(), uuid4()
SECRET = "test-secret"
API = "app.api.statement_imports"


class FakeConn:
    execute = AsyncMock()

    @asynccontextmanager
    async def transaction(self):
        yield


class FakePool:
    @asynccontextmanager
    async def acquire(self):
        yield FakeConn()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def fake_user():
    user_id = uuid4()
    app.dependency_overrides[get_current_user_id] = lambda: user_id
    yield user_id
    app.dependency_overrides.pop(get_current_user_id, None)


@pytest.fixture
def fake_pool():
    app.dependency_overrides[get_pool] = lambda: FakePool()
    yield
    app.dependency_overrides.pop(get_pool, None)


def assert_closed(response):
    assert response.status_code == 409
    assert response.json()["detail"] == CLOSED_PERIOD


def item(**extra):
    return {
        "id": IMPORT, "account_id": ACCOUNT, "account_nickname": "Equity", "file_name": "s.pdf",
        "status": "parsed", "period_start": date(2026, 1, 1), "period_end": date(2026, 1, 31),
        "row_count": 3, "error_detail": None, "created_at": datetime(2026, 2, 1, tzinfo=timezone.utc),
        "reviewed_at": datetime(2026, 2, 2, tzinfo=timezone.utc), "allocated_at": None,
        "added_count": 3, "allocated_count": 3, "progress_step": None, "progress_reviewed_count": None,
        "progress_total_count": None, "progress_updated_at": None,
        "lines_count": 3, "fully_allocated_count": 3, "partly_allocated_count": 0, "not_allocated_count": 0,
        "left_to_allocate": 0, "currency": "KES", "closed_at": None,
        **extra,
    }


# --- ab-168: progress on the uploads list -----------------------------------------


def test_the_uploads_list_carries_each_statements_progress(client, fake_user, fake_pool, monkeypatch):
    row = item(fully_allocated_count=1, partly_allocated_count=1, not_allocated_count=1, left_to_allocate=170)
    monkeypatch.setattr(f"{API}.list_statement_imports", AsyncMock(return_value=([row], 1)))
    monkeypatch.setattr(f"{API}.running_lookups", AsyncMock(return_value=set()))

    body = client.get("/statement-imports").json()["items"][0]

    assert {k: body[k] for k in (
        "lines_count", "fully_allocated_count", "partly_allocated_count", "not_allocated_count",
        "left_to_allocate", "currency", "closed_at",
    )} == {
        "lines_count": 3, "fully_allocated_count": 1, "partly_allocated_count": 1, "not_allocated_count": 1,
        "left_to_allocate": 170.0, "currency": "KES", "closed_at": None,
    }


def test_progress_counts_every_line_in_the_period_and_no_allocation_counts():
    sql = " ".join(statement_imports.ALLOCATION_PROGRESS_JOINS.split())
    # The whole period on the account, not only this upload's rows...
    assert "t.account_id = si.account_id AND t.txn_date BETWEEN si.period_start AND si.period_end" in sql
    # ...falling back to them without a period.
    assert "t.import_id = si.id" in sql
    # Fully allocated = covered by allocations of any kind (a "No allocation"
    # row's allocation has no category and still counts).
    assert "FILTER (WHERE x.allocated >= x.amount) AS fully_allocated_count" in sql
    assert "category_id" not in sql
    assert "LEFT JOIN closed_periods cp ON cp.statement_import_id = si.id AND cp.reopened_at IS NULL" in sql
    assert "{ALLOCATION_PROGRESS_JOINS}" in inspect.getsource(statement_imports)


def test_the_list_count_skips_the_per_row_figures():
    source = inspect.getsource(statement_imports.list_statement_imports)
    assert "SELECT COUNT(*) AS total FROM statement_imports si JOIN accounts a" in source


# --- ab-169: close ------------------------------------------------------------------


@pytest.fixture
def stored(monkeypatch):
    state = {"item": item()}

    async def get_item(conn, *, import_id, user_id):
        return dict(state["item"]) if state["item"] and import_id == IMPORT else None

    async def close(conn, *, statement_import, user_id):
        state["item"] = {**state["item"], "closed_at": datetime(2026, 2, 3, tzinfo=timezone.utc)}
        state["closed_by"] = user_id
        return {"closed_at": state["item"]["closed_at"]}

    async def reopen(conn, *, import_id, user_id):
        if state["item"]["closed_at"] is None:
            return False
        state["item"] = {**state["item"], "closed_at": None}
        return True

    monkeypatch.setattr(f"{API}.get_import_item", get_item)
    monkeypatch.setattr(closed_repo, "close_period", AsyncMock(side_effect=close))
    monkeypatch.setattr(closed_repo, "reopen_period", AsyncMock(side_effect=reopen))
    return state


def test_close_a_fully_allocated_finished_statement(client, fake_user, fake_pool, stored):
    response = client.post(f"/statement-imports/{IMPORT}/close")
    assert response.status_code == 200
    assert response.json()["closed_at"] is not None
    assert stored["closed_by"] == fake_user


def test_close_unknown_statement_is_404(client, fake_user, fake_pool, stored):
    assert client.post(f"/statement-imports/{uuid4()}/close").status_code == 404


@pytest.mark.parametrize(
    "extra,code,detail",
    [
        ({"fully_allocated_count": 2, "partly_allocated_count": 1}, 422, "1 line is still to allocate"),
        ({"fully_allocated_count": 0, "not_allocated_count": 3}, 422, "3 lines are still to allocate"),
        ({"reviewed_at": None}, 422, "Finish this import first"),
        ({"status": "failed"}, 422, "Only a statement with a known period can be locked"),
        ({"period_end": None}, 422, "Only a statement with a known period can be locked"),
        ({"closed_at": datetime(2026, 2, 3, tzinfo=timezone.utc)}, 409, "This period is already locked"),
    ],
)
def test_close_refusals(client, fake_user, fake_pool, stored, extra, code, detail):
    stored["item"] = item(**extra)
    response = client.post(f"/statement-imports/{IMPORT}/close")
    assert response.status_code == code and response.json()["detail"] == detail
    closed_repo.close_period.assert_not_awaited()


def test_lock_with_outstanding_rows_requires_current_count(client, fake_user, fake_pool, stored):
    stored["item"] = item(fully_allocated_count=1, not_allocated_count=1, partly_allocated_count=1)
    url = f"/statement-imports/{IMPORT}/close"
    assert client.post(url, params={"confirmed_unallocated_count": 1}).status_code == 422
    closed_repo.close_period.assert_not_awaited()
    response = client.post(url, params={"confirmed_unallocated_count": 2})
    assert response.status_code == 200
    assert response.json()["closed_at"]
    assert response.json()["not_allocated_count"] == 1
    assert response.json()["partly_allocated_count"] == 1


def test_a_close_that_lost_a_race_is_409(client, fake_user, fake_pool, stored, monkeypatch):
    monkeypatch.setattr(closed_repo, "close_period", AsyncMock(return_value=None))
    response = client.post(f"/statement-imports/{IMPORT}/close")
    assert response.status_code == 409


def test_close_unexpected_errors_are_generic(client, fake_user, fake_pool, monkeypatch):
    monkeypatch.setattr(f"{API}.get_import_item", AsyncMock(side_effect=RuntimeError("relation does not exist")))
    response = client.post(f"/statement-imports/{IMPORT}/close")
    assert response.status_code == 500 and "relation" not in response.text


def test_close_returns_503_when_db_unreachable(client, fake_user):
    assert client.post(f"/statement-imports/{IMPORT}/close").status_code == 503


def test_close_requires_auth(client):
    assert client.post(f"/statement-imports/{IMPORT}/close").status_code == 401


# --- ab-169: reopen -----------------------------------------------------------------


def test_reopen_a_closed_statement(client, fake_user, fake_pool, stored):
    stored["item"] = item(closed_at=datetime(2026, 2, 3, tzinfo=timezone.utc))
    response = client.post(f"/statement-imports/{IMPORT}/reopen")
    assert response.status_code == 200 and response.json()["closed_at"] is None


def test_reopen_an_open_statement_is_409(client, fake_user, fake_pool, stored):
    response = client.post(f"/statement-imports/{IMPORT}/reopen")
    assert response.status_code == 409 and response.json()["detail"] == "This period isn't locked"


def test_reopen_unknown_statement_is_404(client, fake_user, fake_pool, stored):
    assert client.post(f"/statement-imports/{uuid4()}/reopen").status_code == 404


def test_reopen_unexpected_errors_are_generic(client, fake_user, fake_pool, monkeypatch):
    monkeypatch.setattr(f"{API}.get_import_item", AsyncMock(side_effect=RuntimeError("relation does not exist")))
    response = client.post(f"/statement-imports/{IMPORT}/reopen")
    assert response.status_code == 500 and "relation" not in response.text


# --- the 409: transaction routes ----------------------------------------------------


def txn(**extra):
    return {
        "id": TXN, "account_id": ACCOUNT, "txn_date": date(2026, 1, 5), "amount": 100, "currency": "KES",
        "direction": "out", "counterparty": None, "description": "x", "balance_after": None, "status": "partial",
        "import_id": IMPORT, "sub_ledger_id": None, "sub_ledger_name": None, "allocated": 0, **extra,
    }


@pytest.fixture
def closed_txn(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    writes = {
        name: AsyncMock()
        for name in ("insert_allocations", "update_allocation", "delete_allocation",
                     "delete_allocations_for_transaction", "insert_bulk_allocations")
    }
    for name, mock in writes.items():
        monkeypatch.setattr(f"app.api.transactions.{name}", mock)
    monkeypatch.setattr("app.api.transactions.get_transaction", AsyncMock(return_value=txn()))
    monkeypatch.setattr(
        "app.api.transactions.get_allocations",
        AsyncMock(return_value=[{"id": TXN, "category_id": None, "original_amount": 50, "note": None,
                                 "transfer_reason_id": None}]),
    )
    monkeypatch.setattr("app.api.transactions.get_transactions_with_allocated", AsyncMock(return_value=[txn()]))
    yield writes
    for mock in writes.values():
        mock.assert_not_awaited()


def test_add_allocation_in_a_closed_period(client, fake_user, fake_pool, closed_txn):
    assert_closed(client.post(f"/transactions/{TXN}/allocations", json={"allocations": [{"amount": 10}]}))


def test_change_allocation_in_a_closed_period(client, fake_user, fake_pool, closed_txn):
    assert_closed(client.patch(f"/transactions/{TXN}/allocations/{TXN}", json={"note": "n"}))


def test_remove_allocation_in_a_closed_period(client, fake_user, fake_pool, closed_txn):
    assert_closed(client.delete(f"/transactions/{TXN}/allocations/{TXN}"))


def test_clear_allocations_in_a_closed_period(client, fake_user, fake_pool, closed_txn):
    assert_closed(client.delete(f"/transactions/{TXN}/allocations"))


def test_bulk_allocate_with_a_row_in_a_closed_period_refuses_the_lot(client, fake_user, fake_pool, closed_txn):
    assert_closed(client.post("/transactions/bulk-allocate", json={"transaction_ids": [str(TXN)]}))


def test_open_rows_can_still_be_changed(client, fake_user, fake_pool, monkeypatch):
    clear = AsyncMock()
    monkeypatch.setattr("app.api.transactions.get_transaction", AsyncMock(return_value=txn()))
    monkeypatch.setattr("app.api.transactions.get_allocations", AsyncMock(return_value=[]))
    monkeypatch.setattr("app.api.transactions.delete_allocations_for_transaction", clear)
    assert client.delete(f"/transactions/{TXN}/allocations").status_code == 200
    clear.assert_awaited_once()


def test_the_detail_says_which_closed_statement_holds_it(client, fake_user, fake_pool, monkeypatch):
    monkeypatch.setattr("app.api.transactions.get_transaction", AsyncMock(return_value=txn(closed_import_id=IMPORT)))
    monkeypatch.setattr("app.api.transactions.get_allocations", AsyncMock(return_value=[]))
    assert client.get(f"/transactions/{TXN}").json()["closed_import_id"] == str(IMPORT)
    sql = " ".join(inspect.getsource(transactions.get_transaction).split())
    assert '{closed_import_sql("t")} AS closed_import_id' in sql


def test_a_manual_row_cant_be_added_into_a_closed_period(client, fake_user, fake_pool, monkeypatch, closed_periods):
    closed_periods.dates.add(date(2026, 1, 5))
    insert = AsyncMock()
    monkeypatch.setattr("app.api.transactions.get_account", AsyncMock(return_value={"id": ACCOUNT, "currency": "KES"}))
    monkeypatch.setattr("app.api.transactions.list_sub_ledgers", AsyncMock(return_value=[]))
    monkeypatch.setattr("app.api.transactions.insert_manual_transactions", insert)
    body = {"transactions": [{"account_id": str(ACCOUNT), "txn_date": "2026-01-05", "direction": "out", "amount": 5}]}
    assert_closed(client.post("/transactions/batch", json=body))
    insert.assert_not_awaited()


@pytest.mark.parametrize(
    "method,path,target",
    [
        ("delete", f"/transactions/{TXN}/handling", "undo_handling"),
        ("put", f"/transactions/{TXN}/handling/category", "change_handled_category"),
        ("put", f"/transactions/{TXN}/allocation", "edit_allocation"),
        ("delete", f"/transactions/{TXN}", "delete_manual_transaction"),
        ("post", f"/transactions/{TXN}/restore", "restore_manual_transaction"),
    ],
)
def test_service_refusals_reach_the_client_as_409(client, fake_user, fake_pool, monkeypatch, method, path, target):
    monkeypatch.setattr(f"app.api.transactions.{target}", AsyncMock(side_effect=PeriodClosed()))
    body = {"category_id": str(uuid4())} if target == "change_handled_category" else None
    if target == "edit_allocation":
        body = {"kind": "none"}
    kwargs = {"json": body} if body is not None else {}
    assert_closed(getattr(client, method)(path, **kwargs))


@pytest.mark.parametrize(
    "method,path,target",
    [
        ("post", "/category-applies", "apply_groups"),
        ("delete", f"/category-applies/{TXN}", "undo_apply"),
        ("post", f"/category-applies/{TXN}/reopen", "reopen_lines"),
    ],
)
def test_category_apply_refusals_reach_the_client_as_409(client, fake_user, fake_pool, monkeypatch, method, path,
                                                         target):
    monkeypatch.setattr(f"app.api.category_applies.{target}", AsyncMock(side_effect=PeriodClosed()))
    body = {
        "apply_groups": {"groups": [{"transaction_ids": [str(TXN)], "kind": "none"}]},
        "reopen_lines": {"transaction_ids": [str(TXN)]},
    }.get(target)
    kwargs = {"json": body} if body is not None else {}
    assert_closed(getattr(client, method)(path, **kwargs))


# --- the 409: statement routes ------------------------------------------------------


def test_accepting_handled_rows_in_a_closed_period(client, fake_user, fake_pool, monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    accept = AsyncMock(return_value=1)
    monkeypatch.setattr(f"{API}._owned_import", AsyncMock(return_value=item()))
    monkeypatch.setattr(f"{API}._load_preview", AsyncMock(return_value={"rows": [{"id": TXN}]}))
    monkeypatch.setattr(f"{API}.review_tab", lambda row: "handled")
    monkeypatch.setattr(f"{API}.accept_handled_rows", accept)
    assert_closed(client.post(f"/statement-imports/{IMPORT}/handled/accept", json={}))
    accept.assert_not_awaited()


def test_deleting_an_upload_with_rows_in_a_closed_period(client, fake_user, fake_pool, monkeypatch, closed_periods):
    closed_periods.import_ids.add(IMPORT)
    remove = AsyncMock(return_value=3)
    monkeypatch.setattr(f"{API}._owned_import", AsyncMock(return_value=item()))
    monkeypatch.setattr(f"{API}.soft_delete_import", remove)
    assert_closed(client.delete(f"/statement-imports/{IMPORT}"))
    remove.assert_not_awaited()


async def test_confirming_rows_in_a_closed_period(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    rows = AsyncMock()
    monkeypatch.setattr(confirm, "lock_transactions", AsyncMock())
    monkeypatch.setattr(confirm, "get_import_rows", rows)
    with pytest.raises(PeriodClosed):
        await confirm.confirm_import(
            FakeConn(), user_id=uuid4(), statement_import=item(provider="Equity Bank"),
            items=[confirm.ConfirmItem(transaction_id=TXN, category_id=uuid4())], secret=SECRET,
        )
    rows.assert_not_awaited()


# --- the 409: services --------------------------------------------------------------


async def test_applying_to_rows_in_a_closed_period(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    remove = AsyncMock()
    monkeypatch.setattr(applies, "lock_rows_for_apply", AsyncMock(return_value=[{"id": TXN}]))
    monkeypatch.setattr(applies, "delete_allocations", remove)
    with pytest.raises(PeriodClosed):
        await applies.apply_groups(
            FakeConn(), user_id=uuid4(), secret=SECRET,
            groups=[ApplyGroup(transaction_ids=[TXN], kind="none", replace=True)],
        )
    remove.assert_not_awaited()


async def test_editing_a_row_in_a_closed_period(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    undo = AsyncMock()
    monkeypatch.setattr(applies, "lock_rows_for_apply", AsyncMock(return_value=[{"id": TXN, "handled_as": "charge"}]))
    monkeypatch.setattr(applies, "undo_handling", undo)
    with pytest.raises(PeriodClosed):
        await applies.edit_allocation(
            FakeConn(), user_id=uuid4(), transaction_id=TXN, group=ApplyGroup(transaction_ids=[TXN]), secret=SECRET
        )
    undo.assert_not_awaited()


async def test_undoing_an_apply_with_rows_in_a_closed_period(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    undone = AsyncMock()
    monkeypatch.setattr(applies, "lock_apply", AsyncMock(return_value={"undone_at": None, "remember": False}))
    monkeypatch.setattr(applies, "delete_apply_allocations", AsyncMock(return_value=[TXN]))
    monkeypatch.setattr(applies, "mark_apply_undone", undone)
    with pytest.raises(PeriodClosed):
        await applies.undo_apply(FakeConn(), user_id=uuid4(), apply_id=uuid4())
    undone.assert_not_awaited()


async def test_reopening_lines_in_a_closed_period(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    count = AsyncMock(return_value=1)
    monkeypatch.setattr(applies, "lock_apply", AsyncMock(return_value={"undone_at": None, "remember": False}))
    monkeypatch.setattr(applies, "delete_apply_line_allocations", AsyncMock(return_value=[TXN]))
    monkeypatch.setattr(applies, "count_apply_allocations", count)
    with pytest.raises(PeriodClosed):
        await applies.reopen_lines(FakeConn(), user_id=uuid4(), apply_id=uuid4(), transaction_ids=[TXN])
    count.assert_not_awaited()


async def test_filing_earlier_rows_skips_rows_in_a_closed_period(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    apply = AsyncMock()
    monkeypatch.setattr(applies, "lock_apply", AsyncMock(return_value={"undone_at": None, "group_key": "k"}))
    monkeypatch.setattr(applies, "get_uncategorised_rows", AsyncMock(return_value=[{"id": TXN, "direction": "out"}]))
    monkeypatch.setattr(applies, "extract_row_keys", lambda rows, secret: {})
    monkeypatch.setattr(applies, "apply_groups", apply)
    result = await applies.apply_earlier(FakeConn(), user_id=uuid4(), apply_id=uuid4(), secret=SECRET)
    assert result.groups == []
    apply.assert_not_awaited()


def handled_row(id_=TXN, **extra):
    return {"id": id_, "handled_as": "charge", "direction": "out", "amount": 10, "currency": "KES",
            "paired_transaction_id": None, **extra}


async def test_undoing_handling_in_a_closed_period(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    remove = AsyncMock()
    monkeypatch.setattr(handling, "get_handled_transaction", AsyncMock(return_value=handled_row()))
    monkeypatch.setattr(handling, "delete_allocations", remove)
    with pytest.raises(PeriodClosed):
        await handling.undo_handling(FakeConn(), transaction_id=TXN, user_id=uuid4(), secret=SECRET)
    remove.assert_not_awaited()


async def test_undoing_handling_whose_other_side_is_in_a_closed_period(monkeypatch, closed_periods):
    other = uuid4()
    closed_periods.transaction_ids.add(other)
    rows = {TXN: handled_row(paired_transaction_id=other, handled_as="transfer"), other: handled_row(other)}
    unlink = AsyncMock()
    monkeypatch.setattr(handling, "get_handled_transaction",
                        AsyncMock(side_effect=lambda conn, *, transaction_id, user_id: rows[transaction_id]))
    monkeypatch.setattr(handling, "delete_allocations", AsyncMock())
    monkeypatch.setattr(handling, "dismiss_handling", AsyncMock())
    monkeypatch.setattr(handling, "unlink_transfer", unlink)
    with pytest.raises(PeriodClosed):
        await handling.undo_handling(FakeConn(), transaction_id=TXN, user_id=uuid4(), secret=SECRET)
    unlink.assert_not_awaited()


async def test_changing_a_handled_category_in_a_closed_period(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    remove = AsyncMock()
    monkeypatch.setattr(handling, "get_handled_transaction", AsyncMock(return_value=handled_row()))
    monkeypatch.setattr(handling, "get_category",
                        AsyncMock(return_value={"id": uuid4(), "type": "expense", "name": "Fees"}))
    monkeypatch.setattr(handling, "delete_allocations", remove)
    with pytest.raises(PeriodClosed):
        await handling.change_handled_category(FakeConn(), transaction_id=TXN, user_id=uuid4(), category_id=uuid4())
    remove.assert_not_awaited()


async def test_new_upload_rows_in_a_closed_period_arrive_not_allocated(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    apply = AsyncMock()
    monkeypatch.setattr(handling, "lock_import", AsyncMock(return_value={"handled_at": None}))
    monkeypatch.setattr(handling, "get_import_rows", AsyncMock(return_value=[{"id": TXN}]))
    monkeypatch.setattr(handling, "get_owned_providers", AsyncMock(return_value=set()))
    monkeypatch.setattr(handling, "_apply_handling", apply)
    monkeypatch.setattr(handling, "pair_transfers", AsyncMock(return_value=0))
    monkeypatch.setattr(handling, "pair_hand_filed_transfers", AsyncMock(return_value=0))
    monkeypatch.setattr(handling, "mark_import_handled", AsyncMock())
    statement_import = {"id": IMPORT, "account_id": ACCOUNT, "user_id": uuid4(), "provider": "Equity Bank",
                        "period_start": None, "period_end": None}
    await handling.handle_import(FakeConn(), statement_import=statement_import, secret=SECRET)
    assert apply.await_args.kwargs["planned"] == []


async def test_a_sub_ledger_role_change_leaves_closed_rows_alone(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    remove = AsyncMock()
    monkeypatch.setattr(handling, "get_rehandle_rows", AsyncMock(return_value=[handled_row()]))
    monkeypatch.setattr(handling, "delete_allocations", remove)
    assert await handling.rehandle_sub_ledger(FakeConn(), user_id=uuid4(), sub_ledger_id=uuid4(), secret=SECRET) == 0
    remove.assert_not_awaited()


async def test_deleting_a_manual_row_in_a_closed_period(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    remove = AsyncMock()
    monkeypatch.setattr(txn_delete, "lock_transaction_for_delete", AsyncMock(return_value={
        "id": TXN, "import_id": None, "handled_as": None, "transfer_group_id": None}))
    monkeypatch.setattr(txn_delete, "soft_delete_transaction", remove)
    with pytest.raises(PeriodClosed):
        await txn_delete.delete_manual_transaction(FakeConn(), user_id=uuid4(), transaction_id=TXN, secret=SECRET)
    remove.assert_not_awaited()


async def test_restoring_a_manual_row_into_a_closed_period(monkeypatch, closed_periods):
    closed_periods.transaction_ids.add(TXN)
    restore = AsyncMock()
    monkeypatch.setattr(txn_delete, "lock_deleted_manual_transaction", AsyncMock(return_value={"id": TXN}))
    monkeypatch.setattr(txn_delete, "restore_transaction", restore)
    with pytest.raises(PeriodClosed):
        await txn_delete.restore_manual_transaction(FakeConn(), user_id=uuid4(), transaction_id=TXN)
    restore.assert_not_awaited()


@pytest.mark.parametrize(
    "query",
    ["get_waiting_transfer_legs", "get_pair_candidates", "get_hand_filed_legs", "get_hand_pair_candidates"],
)
def test_rows_in_a_closed_period_never_pair(query):
    assert "AND {_OPEN}" in inspect.getsource(getattr(row_handling, query))
    assert row_handling._OPEN == closed_repo.in_open_period_sql("t")
