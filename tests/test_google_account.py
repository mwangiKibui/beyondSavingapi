import json
import os
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import asyncpg
import bcrypt
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.db import get_pool
from app.core.sessions import decode_session, encode_session
from app.main import app
from app.repositories.google_auth import disconnect_identity, find_linked_account
from app.repositories.legal import current_documents
from app.repositories.users import create_user, get_user_by_id
from app.services import google_oauth


@pytest.fixture
def pending_flow(monkeypatch):
    pool = AsyncMock()
    app.dependency_overrides[get_pool] = lambda: pool
    client = TestClient(app, base_url="https://testserver")
    settings = get_settings()
    ticket = google_oauth.random_key()
    user_id = uuid4()
    email = "test@gmail.com"
    payload = {
        "sub": "google-sub", "email": email, "given_name": "Test", "family_name": "User",
        "intent": "signup", "next_path": "/planner", "google_vouches": True,
    }
    client.cookies.set(google_oauth.PENDING_COOKIE, google_oauth.sign_browser_binding(settings, google_oauth.PENDING_COOKIE, ticket))

    async def read(key):
        return json.dumps(payload) if key == ticket and payload else None

    async def consume(namespace, key):
        assert namespace == "pending"
        result = await read(key)
        if result:
            payload.clear()
        return result

    monkeypatch.setattr("app.api.google_account.read_pending_ticket", read)
    monkeypatch.setattr("app.api.google_account.consume_once", consume)
    monkeypatch.setattr("app.api.google_account.check_login_limit", AsyncMock())
    monkeypatch.setattr("app.api.google_account.clear_failed_logins", AsyncMock())
    account = {
        "id": user_id, "email": email, "password_hash": bcrypt.hashpw(b"TestPassword1", bcrypt.gensalt(rounds=4)).decode(),
        "session_version": 4,
    }
    monkeypatch.setattr("app.api.google_account.get_user_by_email", AsyncMock(return_value=account))
    user = {**account, "role": "user", "email_verified": True}
    monkeypatch.setattr("app.api.google_account.get_user_by_id", AsyncMock(return_value=user))
    try:
        yield client, ticket, payload, user, pool
    finally:
        app.dependency_overrides.pop(get_pool)


def test_pending_prefill_is_browser_bound_and_omits_subject(pending_flow):
    client, ticket, _, _, _ = pending_flow
    assert client.get(f"/auth/google/pending/{ticket}").json() == {
        "given_name": "Test", "family_name": "User", "email": "test@gmail.com", "intent": "signup",
    }
    client.cookies.clear()
    assert client.get(f"/auth/google/pending/{ticket}").status_code == 410


def test_signup_consumes_ticket_and_records_google_profile(pending_flow, monkeypatch):
    client, ticket, _, user, _ = pending_flow
    create = AsyncMock(return_value=user)
    monkeypatch.setattr("app.api.google_account.create_user", create)
    document_ids = [str(uuid4()), str(uuid4())]
    body = {"ticket": ticket, "first_name": "Test", "last_name": "User", "password": "TestPassword1",
            "accept_terms": True, "document_ids": document_ids}
    assert client.post("/auth/google/complete-signup", json={**body, "accept_terms": False}).status_code == 422
    response = client.post("/auth/google/complete-signup", json=body)
    assert response.status_code == 201
    assert response.json() == {"next": "/planner"}
    assert [str(value) for value in create.await_args.kwargs["consent_document_ids"]] == document_ids
    assert create.await_args.kwargs["google"].google_vouches
    assert decode_session(response.cookies["bs_session"])["method"] == "google"
    assert client.post("/auth/google/complete-signup", json=body).status_code == 410


def test_unverified_existing_account_can_resend_and_then_connect(pending_flow, monkeypatch):
    client, ticket, payload, user, _ = pending_flow
    payload.update(intent="connect", user_id=str(user["id"]))
    user["email_verified"] = False
    link = AsyncMock(return_value=user["email"])
    queue_email = AsyncMock()
    notification = Mock()
    monkeypatch.setattr("app.api.google_account.connect_identity", link)
    monkeypatch.setattr("app.api.google_account._queue_verification_email", queue_email)
    monkeypatch.setattr("app.api.google_account.send_google_connection_email", notification)
    body = {"ticket": ticket, "password": "TestPassword1"}

    assert client.post("/auth/google/connect", json={**body, "password": "Wrong"}).status_code == 401
    response = client.post("/auth/google/connect", json=body)
    assert response.status_code == 403 and response.json()["code"] == "email_unverified"
    link.assert_not_awaited()
    assert client.post("/auth/google/connect/resend", json=body).status_code == 204
    queue_email.assert_awaited_once()

    user["email_verified"] = True
    assert client.post("/auth/google/connect", json=body).json() == {"next": "/planner"}
    link.assert_awaited_once()
    assert notification.call_args.args[2] == "connected"
    assert client.post("/auth/google/connect", json=body).status_code == 410


def test_admin_cannot_connect_from_a_pending_ticket(pending_flow):
    client, ticket, payload, user, _ = pending_flow
    payload.update(intent="connect", user_id=str(user["id"]))
    user["role"] = "admin"
    assert client.post("/auth/google/connect", json={"ticket": ticket, "password": "TestPassword1"}).status_code == 403
    assert "bs_session" not in client.cookies


def test_disconnect_reissues_a_password_session(pending_flow, monkeypatch):
    client, _, _, user, pool = pending_flow
    token, csrf, _ = encode_session(user["id"], 4, method="google")
    client.cookies.set("bs_session", token)
    client.cookies.set("bs_csrf", csrf)
    pool.fetchrow.return_value = {"session_version": 4, "role": "user", "verification_blocked": False}
    monkeypatch.setattr("app.api.google_account.disconnect_identity", AsyncMock(return_value=5))
    email = Mock()
    monkeypatch.setattr("app.api.google_account.send_google_connection_email", email)

    response = client.request("DELETE", "/me/google", json={"password": "TestPassword1"}, headers={"X-CSRF-Token": csrf})

    assert response.status_code == 204
    claims = decode_session(response.cookies["bs_session"])
    assert claims["sv"] == 5 and claims["method"] == "password"
    assert email.call_args.args[2] == "disconnected"


@pytest.mark.asyncio
@pytest.mark.parametrize("email_domain,verified", [("gmail.com", True), ("example.com", False)])
async def test_google_signup_and_disconnect_preserve_consent_and_password(email_domain, verified):
    dsn = os.getenv("LEGAL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Requires a disposable migrated PostgreSQL database")
    profile = google_oauth.GoogleProfile(sub=str(uuid4()), email=f"test-{uuid4()}@{email_domain}")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2) as pool:
        ids = [doc["id"] for doc in await current_documents(pool)]
        user = await create_user(
            pool, email=profile.email, first_name="Test", last_name="User", password_hash="preserved",
            consent_document_ids=ids, ip=None, user_agent=None, google=profile,
        )
        user_id = user["id"]
        try:
            assert (await get_user_by_id(pool, user_id))["email_verified"] == verified
            assert (await find_linked_account(pool, profile.sub))["id"] == user_id
            assert await pool.fetchval(
                "SELECT count(*) FROM user_consents WHERE user_id = $1 AND method = 'signup_google'", user_id,
            ) == 2
            assert await disconnect_identity(pool, user_id, user["session_version"]) == 2
            assert await find_linked_account(pool, profile.sub) is None
            assert await pool.fetchval("SELECT password_hash FROM users WHERE id = $1", user_id) == "preserved"
        finally:
            await pool.execute("DELETE FROM users WHERE id = $1", user_id)


def test_settings_issues_a_password_bound_grant(pending_flow, monkeypatch):
    client, _, _, user, pool = pending_flow
    token, csrf, _ = encode_session(user["id"], 4)
    client.cookies.set("bs_session", token)
    client.cookies.set("bs_csrf", csrf)
    pool.fetchrow.return_value = {"session_version": 4, "role": "user", "verification_blocked": False}
    grant = AsyncMock(return_value="x" * 43)
    monkeypatch.setattr("app.api.google_account._google_enabled", lambda: True)
    monkeypatch.setattr("app.api.google_account.create_link_grant", grant)

    response = client.post("/me/google/connect-start", json={"password": "TestPassword1"}, headers={"X-CSRF-Token": csrf})

    assert response.status_code == 200
    grant.assert_awaited_once_with(str(user["id"]), token)
    assert response.json()["url"] == "/api/backend/auth/google/start?intent=link&grant=" + "x" * 43
