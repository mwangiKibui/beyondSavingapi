import os
import smtplib
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.api.auth import send_verification_email
from app.core.config import get_settings
from app.core.db import get_pool
from app.core.sessions import encode_session
from app.main import app
from app.repositories.email_verification import (
    VerificationRateLimited,
    consume_verification_token,
    issue_verification_token,
)
from app.repositories.users import get_cookie_session_user, update_user_profile
from app.services.email.sender import deliver_account_email, send_email


def test_smtp_sender_uses_the_account_address_and_stream(monkeypatch):
    smtp = MagicMock()
    monkeypatch.setattr("app.services.email.sender.smtplib.SMTP", smtp)
    settings = get_settings().model_copy(update={
        "smtp_host": "mailpit", "smtp_port": 1025, "smtp_starttls": False,
        "email_from_account": "accounts@example.com", "email_account_stream": "outbound",
    })

    send_verification_email(settings, "user@example.com", "http://localhost/verify-email?token=test")
    message = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]

    smtp.assert_called_once_with("mailpit", 1025, timeout=5)
    assert message["From"] == "accounts@example.com"
    assert message["To"] == "user@example.com"
    assert message["X-PM-Message-Stream"] == "outbound"
    assert "/verify-email?token=test" in message.get_content()


def test_smtp_failure_does_not_escape_or_log_token(monkeypatch, caplog):
    def unavailable(*args, **kwargs):
        raise OSError("secret test link")

    monkeypatch.setattr("app.services.email.sender.smtplib.SMTP", unavailable)
    settings = get_settings().model_copy(update={"smtp_host": "mailpit"})

    deliver_account_email(send_verification_email, settings, "user@example.com", "secret test link")

    assert "Account email delivery failed" in caplog.text
    assert "secret test link" not in caplog.text


def test_sender_supports_plain_text_html_and_headers(monkeypatch):
    smtp = MagicMock()
    monkeypatch.setattr("app.services.email.sender.smtplib.SMTP", smtp)
    settings = get_settings().model_copy(update={"smtp_host": "mailpit", "smtp_starttls": False})

    send_email(settings, "user@example.com", "Hello", "Plain", html="<p>HTML</p>", headers={"X-Test": "mail"})

    message = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
    assert message["X-Test"] == "mail"
    assert [(part.get_content_type(), part.get_content().strip()) for part in message.iter_parts()] == [
        ("text/plain", "Plain"), ("text/html", "<p>HTML</p>"),
    ]


@pytest.fixture
def session(monkeypatch):
    user_id = uuid4()
    pool = AsyncMock()
    app.dependency_overrides[get_pool] = lambda: pool
    monkeypatch.setattr("app.api.users.get_user_by_id", AsyncMock(return_value={
        "id": user_id, "email": "user@example.com", "first_name": "Test", "last_name": "User",
        "default_currency": "KES", "near_threshold": 0.8, "created_at": datetime.now(timezone.utc),
        "role": "user", "email_verified": False, "verification_blocked": True,
    }))
    client = TestClient(app, base_url="https://testserver")
    token, csrf, _ = encode_session(user_id, 1)
    client.cookies.set("bs_session", token)
    client.cookies.set("bs_csrf", csrf)
    try:
        yield client, pool, {"X-CSRF-Token": csrf}
    finally:
        app.dependency_overrides.pop(get_pool)


@pytest.mark.parametrize("blocked", [True, False])
def test_gate_applies_only_after_deadline(session, blocked, monkeypatch):
    client, pool, _ = session
    pool.fetchrow.return_value = {"session_version": 1, "verification_blocked": blocked}
    monkeypatch.setattr("app.api.accounts.list_accounts", AsyncMock(return_value=([], 0)))

    response = client.get("/accounts")

    assert response.status_code == (403 if blocked else 200)
    if blocked:
        assert response.json()["code"] == "email_unverified"
    assert client.get("/users/me").status_code == 200


def test_blocked_account_can_resend_and_log_out(session, monkeypatch):
    client, pool, csrf = session
    pool.fetchrow.return_value = {"session_version": 1, "verification_blocked": True}
    issue = AsyncMock(return_value=None)
    monkeypatch.setattr("app.api.auth.issue_verification_token", issue)
    assert client.post("/auth/verify-email/resend").status_code == 403
    assert client.post("/auth/verify-email/resend", headers=csrf).status_code == 204
    issue.side_effect = VerificationRateLimited
    assert client.post("/auth/verify-email/resend", headers=csrf).status_code == 429
    assert client.post("/auth/logout", headers=csrf).status_code == 204


def test_verify_returns_generic_error_for_invalid_links(session, monkeypatch):
    client, _, _ = session
    monkeypatch.setattr("app.api.auth.consume_verification_token", AsyncMock(side_effect=[False, True]))
    assert client.post("/auth/verify-email", json={"token": "invalid"}).status_code == 400
    assert client.post("/auth/verify-email", json={"token": "valid"}).status_code == 204


@pytest.mark.asyncio
async def test_tokens_are_hashed_expire_and_cannot_be_reused_after_email_changes():
    dsn = os.getenv("EMAIL_VERIFICATION_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set EMAIL_VERIFICATION_TEST_DATABASE_URL to a disposable migrated PostgreSQL database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2) as pool:
        email = f"{uuid4()}@example.com"
        user_id = await pool.fetchval(
            "INSERT INTO users (email, first_name, last_name, password_hash) VALUES ($1, 'Test', 'User', 'unused') RETURNING id",
            email,
        )
        try:
            initial = await get_cookie_session_user(pool, user_id)
            assert initial["verification_required_from"] > datetime.now(timezone.utc)
            assert not initial["verification_blocked"]
            _, expired = await issue_verification_token(pool, user_id)
            row = await pool.fetchrow("SELECT token_hash FROM email_verification_tokens WHERE user_id = $1", user_id)
            assert row["token_hash"] != expired
            await pool.execute("UPDATE email_verification_tokens SET expires_at = now() WHERE user_id = $1", user_id)
            assert not await consume_verification_token(pool, expired)

            _, old_token = await issue_verification_token(pool, user_id)
            _, current = await issue_verification_token(pool, user_id)
            with pytest.raises(VerificationRateLimited):
                await issue_verification_token(pool, user_id)

            assert await consume_verification_token(pool, current)
            assert not await consume_verification_token(pool, current)
            assert not await consume_verification_token(pool, old_token)
            assert await pool.fetchval("SELECT email_verified_at IS NOT NULL FROM users WHERE id = $1", user_id)

            updated = await update_user_profile(
                pool, user_id=user_id, first_name="Test", last_name="User", email=f"changed-{email}",
            )
            assert not updated["email_verified"]
            assert not updated["verification_blocked"]
            assert updated["verification_required_from"] > datetime.now(timezone.utc)
            assert not await consume_verification_token(pool, old_token)
        finally:
            await pool.execute("DELETE FROM users WHERE id = $1", user_id)


def test_sender_retries_a_dropped_smtp_greeting(monkeypatch):
    connection = MagicMock()
    smtp = MagicMock(side_effect=[smtplib.SMTPServerDisconnected("timed out"), connection])
    monkeypatch.setattr("app.services.email.sender.smtplib.SMTP", smtp)
    settings = get_settings().model_copy(update={"smtp_host": "mailpit", "smtp_starttls": False})

    send_verification_email(settings, "user@example.com", "http://localhost/verify-email?token=test")

    assert [attempt.kwargs["timeout"] for attempt in smtp.call_args_list] == [5, 15]
    connection.__enter__.return_value.send_message.assert_called_once()
