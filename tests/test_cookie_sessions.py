from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import bcrypt
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.db import get_pool
from app.core.login_limits import check_login_limit as redis_login_limit
from app.core.sessions import encode_session
from app.main import app


@pytest.fixture
def session_client(monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_allow_bearer", False)
    pool = AsyncMock()
    app.dependency_overrides[get_pool] = lambda: pool
    try:
        yield TestClient(app, base_url="https://testserver"), pool
    finally:
        app.dependency_overrides.pop(get_pool)


def _session(client, user_id, version=1, **options):
    token, csrf, _ = encode_session(user_id, version, **options)
    client.cookies.set("bs_session", token)
    client.cookies.set("bs_csrf", csrf)
    return {"X-CSRF-Token": csrf}


def _profile(user_id, role="user", version=1):
    return {
        "id": user_id, "email": f"{user_id}@example.com", "first_name": "Demo", "last_name": "User",
        "default_currency": "KES", "near_threshold": 0.8, "created_at": datetime.now(timezone.utc),
        "role": role, "session_version": version,
    }


def test_login_sets_cookies_without_returning_a_token(session_client, monkeypatch):
    client, pool = session_client
    user = _profile(uuid4())
    user["password_hash"] = bcrypt.hashpw(b"Password123", bcrypt.gensalt(rounds=4)).decode()
    for name in ("check_login_limit", "clear_failed_logins"):
        monkeypatch.setattr(f"app.api.auth.{name}", AsyncMock())
    monkeypatch.setattr("app.api.auth.get_user_by_email", AsyncMock(return_value=user))
    monkeypatch.setattr("app.api.users.get_user_by_id", AsyncMock(return_value=user))
    pool.fetchrow.return_value = {"session_version": 1, "verification_blocked": False}

    response = client.post("/auth/login", json={"email": user["email"], "password": "Password123"})

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    cookies = {cookie.split("=")[0]: cookie.lower() for cookie in response.headers.get_list("set-cookie")}
    assert all(flag in cookies["bs_session"] for flag in ("httponly", "secure", "samesite=lax", "path=/"))
    assert "httponly" not in cookies["bs_csrf"]
    assert client.get("/users/me").json()["id"] == str(user["id"])


def test_cookie_writes_require_the_header_and_cookie_to_match_the_session(session_client):
    client, pool = session_client
    pool.fetchrow.return_value = {"session_version": 1, "verification_blocked": False}
    headers = _session(client, uuid4())

    assert client.post("/auth/logout").status_code == 403
    assert client.post("/auth/logout", headers={"X-CSRF-Token": "incorrect"}).status_code == 403
    client.cookies.set("bs_csrf", "incorrect")
    assert client.post("/auth/logout", headers={"X-CSRF-Token": "incorrect"}).status_code == 403
    client.cookies.set("bs_csrf", headers["X-CSRF-Token"])
    response = client.post("/auth/logout", headers=headers)
    assert response.status_code == 204
    assert len(response.headers.get_list("set-cookie")) == 3
    assert all("Max-Age=0" in cookie for cookie in response.headers.get_list("set-cookie"))


def test_logout_all_bumps_version_and_old_cookie_is_rejected(session_client):
    client, pool = session_client
    user_id = uuid4()
    pool.fetchrow.return_value = {"session_version": 1, "verification_blocked": False}
    headers = _session(client, user_id)
    saved_token = client.cookies["bs_session"]

    response = client.post("/auth/logout-all", headers=headers)
    assert response.status_code == 204
    assert "session_version = session_version + 1" in pool.execute.await_args.args[0]
    assert pool.execute.await_args.args[1] == user_id

    client.cookies.set("bs_session", saved_token)
    pool.fetchrow.return_value = {"session_version": 2, "verification_blocked": False}
    assert client.get("/users/me").status_code == 401


def test_bearer_disabled_by_default(session_client):
    client, _ = session_client
    token, _, _ = encode_session(uuid4(), 1)
    assert client.get("/users/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_impersonation_cookie_is_read_only_and_exit_restores_admin(session_client, monkeypatch):
    client, pool = session_client
    admin, target, audit_id = _profile(uuid4(), "admin"), _profile(uuid4()), uuid4()
    profiles = {admin["id"]: admin, target["id"]: target}

    async def get_user(_pool, user_id):
        return profiles.get(user_id)

    for path in ("app.api.admin", "app.api.users", "app.core.security"):
        monkeypatch.setattr(f"{path}.get_user_by_id", get_user)
    monkeypatch.setattr("app.api.admin.create_impersonation_session", AsyncMock(return_value=audit_id))
    end_audit = AsyncMock()
    monkeypatch.setattr("app.api.admin.end_impersonation_session", end_audit)
    async def session_state(sql, *args):
        if "impersonation_audit_log" in sql:
            return {"session_version": 1, "target_role": "user", "admin_version": 1, "admin_role": "admin"}
        return {"session_version": 1, "verification_blocked": False}

    pool.fetchrow.side_effect = session_state
    headers = _session(client, admin["id"])

    response = client.post(f'/admin/users/{target["id"]}/impersonate', headers=headers)
    assert response.json() == {"read_only": True}
    assert any(cookie.startswith("bs_admin_session=") and "HttpOnly" in cookie
               for cookie in response.headers.get_list("set-cookie"))
    profile = client.get("/users/me").json()
    assert profile["id"] == str(target["id"])
    assert profile["impersonating"]["read_only"]
    assert client.patch("/users/me", headers=headers, json={}).status_code == 403
    assert client.post("/admin/impersonation/end", headers=headers).status_code == 200
    end_audit.assert_awaited_once_with(pool, session_id=audit_id)
    assert client.get("/users/me").json()["id"] == str(admin["id"])


@pytest.mark.parametrize(("ip_attempts", "email_failures"), [(11, 0), (1, 5)])
def test_login_rate_limit_returns_generic_error(session_client, monkeypatch, ip_attempts, email_failures):
    client, _ = session_client
    redis = AsyncMock()
    redis.eval.side_effect = [ip_attempts, email_failures + 1]
    monkeypatch.setattr("app.core.login_limits.get_redis", lambda: redis)
    monkeypatch.setattr("app.api.auth.check_login_limit", redis_login_limit)

    response = client.post("/auth/login", json={"email": "demo@example.com", "password": "Password123"})

    assert response.status_code == 429
    assert response.json()["detail"] == "Too many sign-in attempts. Try again later."
