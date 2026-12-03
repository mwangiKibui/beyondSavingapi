import logging
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app

SAMPLE_ITEM = {
    "id": str(uuid4()),
    "account_id": str(uuid4()),
    "account_nickname": "My Mpesa",
    "file_name": "statement.pdf",
    "status": "pending",
    "period_start": None,
    "period_end": None,
    "row_count": None,
    "error_detail": None,
    "created_at": "2026-09-17T00:00:00Z",
}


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


# ab-168: the period figures are null until a statement is parsed.
NO_ALLOCATION_PROGRESS = {
    "lines_count": None, "fully_allocated_count": None, "partly_allocated_count": None,
    "not_allocated_count": None, "left_to_allocate": None, "currency": None, "closed_at": None,
}


def test_list_statement_imports_requires_auth(client):
    response = client.get("/statement-imports")
    assert response.status_code == 401


def test_list_statement_imports_returns_503_when_db_unreachable(client, fake_user):
    response = client.get("/statement-imports")
    assert response.status_code == 503


def test_list_statement_imports_defaults(client, fake_user, fake_pool, monkeypatch):
    mock_list = AsyncMock(return_value=([SAMPLE_ITEM], 1))
    monkeypatch.setattr("app.api.statement_imports.list_statement_imports", mock_list)

    response = client.get("/statement-imports")

    assert response.status_code == 200
    body = response.json()
    assert body == {"items": [{**SAMPLE_ITEM, "file_type": "pdf", "reviewed_at": None, "allocated_at": None, "added_count": None, "allocated_count": None,
                               "progress": None, "ai_lookup": None, **NO_ALLOCATION_PROGRESS}],
                    "total": 1, "page": 1,
                    "page_size": 10}

    _, kwargs = mock_list.call_args
    assert kwargs["user_id"] == fake_user
    assert kwargs["page"] == 1
    assert kwargs["page_size"] == 10
    assert kwargs["search"] is None
    assert kwargs["status"] is None
    assert kwargs["account_id"] is None
    assert kwargs["sort_dir"] == "desc"


def test_list_statement_imports_forwards_all_query_params(client, fake_user, fake_pool, monkeypatch):
    mock_list = AsyncMock(return_value=([], 0))
    monkeypatch.setattr("app.api.statement_imports.list_statement_imports", mock_list)
    account_id = uuid4()

    response = client.get(
        "/statement-imports",
        params={
            "page": 2,
            "page_size": 20,
            "search": "statement",
            "status": "failed",
            "account_id": str(account_id),
            "sort_dir": "asc",
        },
    )

    assert response.status_code == 200
    _, kwargs = mock_list.call_args
    assert kwargs["page"] == 2
    assert kwargs["page_size"] == 20
    assert kwargs["search"] == "statement"
    assert kwargs["status"] == "failed"
    assert kwargs["account_id"] == account_id
    assert kwargs["sort_dir"] == "asc"


@pytest.mark.parametrize(
    "params",
    [
        {"page_size": 15},
        {"status": "unknown"},
        {"sort_dir": "upwards"},
        {"account_id": "not-a-uuid"},
        {"page": 0},
    ],
)
def test_list_statement_imports_rejects_invalid_query_params(client, fake_user, params):
    response = client.get("/statement-imports", params=params)
    assert response.status_code == 422


def test_list_statement_imports_logs_and_returns_generic_500_on_unexpected_error(
    client, fake_user, fake_pool, monkeypatch, caplog
):
    mock_list = AsyncMock(side_effect=RuntimeError("connection reset, secret=xyz"))
    monkeypatch.setattr("app.api.statement_imports.list_statement_imports", mock_list)

    with caplog.at_level(logging.ERROR):
        response = client.get("/statement-imports")

    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "Something went wrong. Please try again."
    assert "secret=xyz" not in body["detail"]

    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(error_records) == 1
    assert error_records[0].exc_info is not None


def test_list_includes_review_progress(client, fake_user, fake_pool, monkeypatch):
    """ab-265: the list shows where each import's review is."""
    reviewing = {**SAMPLE_ITEM, "id": str(uuid4()), "status": "parsed", "reviewed_at": None,
                 "progress_step": "review", "progress_reviewed_count": 12, "progress_total_count": 40,
                 "progress_updated_at": "2026-11-11T12:00:00Z"}
    done = {**SAMPLE_ITEM, "id": str(uuid4()), "status": "parsed", "reviewed_at": "2026-11-10T09:00:00Z",
            "progress_step": None, "progress_reviewed_count": None, "progress_total_count": None,
            "progress_updated_at": None}
    monkeypatch.setattr("app.api.statement_imports.list_statement_imports",
                        AsyncMock(return_value=([reviewing, done], 2)))
    items = client.get("/statement-imports").json()["items"]
    # ab-296: an old saved draft belongs to what is now the Allocation step.
    assert items[0]["progress"] == {"step": "allocation", "reviewed_count": 12, "total_count": 40,
                                    "updated_at": "2026-11-11T12:00:00Z"}
    assert items[0]["reviewed_at"] is None
    assert items[1]["progress"] is None and items[1]["reviewed_at"] == "2026-11-10T09:00:00Z"



def test_list_says_when_the_user_moved_on_to_review(client, fake_user, fake_pool, monkeypatch):
    """ab-296: allocated_at - on the Review step, not finished yet."""
    in_review = {**SAMPLE_ITEM, "id": str(uuid4()), "status": "parsed", "reviewed_at": None,
                 "allocated_at": "2026-11-18T10:00:00Z", "progress_step": None, "progress_reviewed_count": None,
                 "progress_total_count": None, "progress_updated_at": None}
    monkeypatch.setattr("app.api.statement_imports.list_statement_imports",
                        AsyncMock(return_value=([in_review], 1)))
    item = client.get("/statement-imports").json()["items"][0]
    assert item["allocated_at"] == "2026-11-18T10:00:00Z" and item["reviewed_at"] is None



def test_list_says_how_many_rows_each_upload_added(client, fake_user, fake_pool, monkeypatch):
    """ab-297: 0 added from a parsed statement = it was already uploaded."""
    dup = {**SAMPLE_ITEM, "id": str(uuid4()), "status": "parsed", "reviewed_at": None, "added_count": 0,
           "progress_step": None, "progress_reviewed_count": None, "progress_total_count": None,
           "progress_updated_at": None}
    monkeypatch.setattr("app.api.statement_imports.list_statement_imports", AsyncMock(return_value=([dup], 1)))
    assert client.get("/statement-imports").json()["items"][0]["added_count"] == 0


def test_ab338_the_list_marks_uploads_whose_ai_lookup_is_running(client, fake_user, fake_pool, monkeypatch):
    looking = {**SAMPLE_ITEM, "id": str(uuid4()), "status": "parsed", "reviewed_at": None,
               "progress_step": None, "progress_reviewed_count": None, "progress_total_count": None,
               "progress_updated_at": None}
    quiet = {**looking, "id": str(uuid4())}
    reading = {**looking, "id": str(uuid4()), "status": "pending"}
    monkeypatch.setattr("app.api.statement_imports.list_statement_imports",
                        AsyncMock(return_value=([looking, quiet, reading], 3)))
    running = AsyncMock(return_value={UUID(looking["id"])})
    monkeypatch.setattr("app.api.statement_imports.running_lookups", running)
    items = client.get("/statement-imports").json()["items"]
    assert [i["ai_lookup"] for i in items] == ["running", None, None]
    # Only parsed uploads can have one.
    assert running.await_args.args[0] == [UUID(looking["id"]), UUID(quiet["id"])]
