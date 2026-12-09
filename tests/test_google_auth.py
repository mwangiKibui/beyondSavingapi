import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import httpx
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.db import get_pool
from app.core.sessions import decode_session, encode_session
from app.main import app
from app.repositories.google_auth import audit_google_event, connect_identity, find_linked_account, mark_linked_login
from app.services import google_oauth


class RedisFlow:
    def __init__(self):
        self.data = {}

    async def set(self, key, value, *, ex, nx):
        assert ex == 600 and nx
        if key in self.data:
            return False
        self.data[key] = value
        return True

    async def getdel(self, key):
        return self.data.pop(key, None)


@pytest.fixture
def flow(monkeypatch):
    settings = get_settings()
    for key, value in {
        "google_client_id": "test-client",
        "google_client_secret": "test-only",
        "google_redirect_uri": "https://testserver/api/backend/auth/google/callback",
        "frontend_url": "https://testserver",
    }.items():
        monkeypatch.setattr(settings, key, value)
    redis = RedisFlow()
    pool = AsyncMock()
    pool.fetchrow.return_value = None
    monkeypatch.setattr(google_oauth, "get_redis", lambda: redis)
    app.dependency_overrides[get_pool] = lambda: pool
    try:
        yield TestClient(app, base_url="https://testserver", follow_redirects=False), redis, pool
    finally:
        app.dependency_overrides.pop(get_pool)


@pytest.fixture(scope="module")
def issuer():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, "Test identity issuer")])
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(private_key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1)).sign(private_key, hashes.SHA256())
    )
    return private_key, cert.public_bytes(serialization.Encoding.PEM).decode()


def _start(client, **params):
    response = client.get("/auth/google/start", params=params)
    assert response.status_code == 303
    url = urlsplit(response.headers["location"])
    assert (url.scheme, url.netloc) == ("https", "accounts.google.com")
    return {name: values[0] for name, values in parse_qs(url.query).items()}, response


def _provider(monkeypatch, issuer, authorization, **overrides):
    private_key, cert = issuer
    now = int(datetime.now(timezone.utc).timestamp())
    claims = {
        "sub": "google-subject", "email": "person@gmail.com", "email_verified": True,
        "iss": "https://accounts.google.com", "aud": "test-client", "nonce": authorization["nonce"],
        "given_name": "Test", "family_name": "Person", "iat": now - 90, "exp": now + 300, **overrides,
    }
    signed = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test"})
    requests = []

    def token_endpoint(request):
        requests.append(request)
        return httpx.Response(200, json={"id_token": signed, "access_token": "discard-me"})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        google_oauth.httpx, "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(token_endpoint), **kwargs),
    )
    monkeypatch.setattr(google_oauth.id_token, "_fetch_certs", lambda *_: {"test": cert})
    return requests


def _callback(client, authorization):
    return client.get("/auth/google/callback", params={"state": authorization["state"], "code": "provider-code"})


def test_linked_account_signs_in_with_pkce_and_state_is_single_use(flow, issuer, monkeypatch):
    client, redis, pool = flow
    account_id = uuid4()
    pool.fetchrow.return_value = {"id": account_id, "role": "user", "session_version": 4}
    pool.fetchval.return_value = True

    auth, start = _start(client, next="/planner")
    cookie = start.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie
    assert auth["code_challenge_method"] == "S256"
    assert auth["scope"] == "openid email profile"
    assert auth["access_type"] == "online"
    assert auth["prompt"] == "select_account"
    saved = json.loads(redis.data[f"auth:google:state:{auth['state']}"])
    assert saved["verifier"] != auth["code_challenge"]

    requests = _provider(monkeypatch, issuer, auth)
    response = _callback(client, auth)
    assert response.headers["location"] == "https://testserver/planner"
    claims = decode_session(client.cookies["bs_session"])
    assert claims["sub"] == str(account_id) and claims["sv"] == 4 and claims["method"] == "google"
    submitted = parse_qs(requests[0].content.decode())
    assert submitted["code_verifier"] == [saved["verifier"]]
    assert submitted["redirect_uri"] == [get_settings().google_redirect_uri]
    assert str(requests[0].url) == google_oauth.GOOGLE_TOKEN_URL

    client.cookies.set(google_oauth.OAUTH_COOKIE, google_oauth.sign_browser_binding(
        get_settings(), google_oauth.OAUTH_COOKIE, auth["state"],
    ))
    assert _callback(client, auth).headers["location"].endswith("/login?error=google")
    assert len(requests) == 1
    assert pool.execute.await_args.args[2] == "login_failed"


def test_browser_state_mismatch_leaves_the_real_flow_intact(flow):
    client, redis, _ = flow
    auth, _ = _start(client)

    assert _callback(client, {"state": google_oauth.random_key()}).headers["location"].endswith("/login?error=google")
    assert f"auth:google:state:{auth['state']}" in redis.data


@pytest.mark.parametrize("value", ["//example.com", "https://example.com", "/\\example.com", "/settings?redirect=https://example.com"])
def test_rejects_unapproved_destinations(flow, value):
    client, redis, _ = flow
    response = client.get("/auth/google/start", params={"next": value})
    assert response.headers["location"].endswith("/login?error=google")
    assert not redis.data


@pytest.mark.parametrize("overrides", [
    {"nonce": "other-nonce"}, {"aud": "other-client"}, {"iss": "https://issuer.example"},
    {"exp": 1}, {"azp": "other-client"}, {"email_verified": False},
])
def test_rejects_invalid_google_claims(flow, issuer, monkeypatch, overrides):
    client, redis, pool = flow
    auth, _ = _start(client)
    _provider(monkeypatch, issuer, auth, **overrides)

    response = _callback(client, auth)

    assert response.headers["location"].endswith("/login?error=google")
    assert "bs_session" not in client.cookies
    assert not redis.data
    assert pool.execute.await_args.args[2] == "login_failed"


@pytest.mark.parametrize("known", [False, True])
def test_callback_creates_browser_bound_signup_or_connect_ticket(flow, issuer, monkeypatch, known):
    client, redis, pool = flow
    match = {"id": uuid4(), "role": "user"} if known else None
    pool.fetchrow.side_effect = [None, match]
    auth, _ = _start(client)
    _provider(monkeypatch, issuer, auth, email="person@example.com")

    response = _callback(client, auth)
    url = urlsplit(response.headers["location"])
    assert url.path == ("/connect-google" if known else "/signup/google")
    ticket = parse_qs(url.query)["ticket"][0]
    pending = json.loads(redis.data[f"auth:google:pending:{ticket}"])
    assert pending["user_id"] == (str(match["id"]) if match else None)
    assert pending["google_vouches"] is False
    assert pending["intent"] == ("connect" if known else "signup")
    assert "access_token" not in pending
    assert "bs_session" not in client.cookies
    assert google_oauth.browser_matches(
        get_settings(), google_oauth.PENDING_COOKIE, client.cookies[google_oauth.PENDING_COOKIE], ticket,
    )


@pytest.mark.parametrize("linked,role", [(True, "admin"), (False, "super_admin")])
def test_refuses_google_sign_in_for_admins(flow, issuer, monkeypatch, linked, role):
    client, _, pool = flow
    account = {"id": uuid4(), "role": role}
    pool.fetchrow.side_effect = [account] if linked else [None, account]
    auth, _ = _start(client)
    _provider(monkeypatch, issuer, auth)

    response = _callback(client, auth)

    assert response.headers["location"].endswith("/login?error=use_password")
    assert "bs_session" not in client.cookies
    assert pool.execute.await_args.args[2] == "link_refused_admin"


def test_link_requires_a_password_grant(flow):
    client, redis, _ = flow
    response = client.get("/auth/google/start", params={"intent": "link"})
    assert response.headers["location"].endswith("/login?error=google")
    assert not redis.data


def test_explicit_link_consumes_grant_and_is_bound_to_the_password_session(flow, issuer, monkeypatch):
    client, redis, pool = flow
    user_id = uuid4()
    session, _, _ = encode_session(user_id, 2)
    client.cookies.set("bs_session", session)
    pool.fetchrow.return_value = {"session_version": 2, "verification_blocked": False}
    link = AsyncMock(return_value=None)
    monkeypatch.setattr("app.api.google_auth.connect_identity", link)
    grant = google_oauth.random_key()
    redis.data[f"auth:google:link_grant:{grant}"] = json.dumps({
        "user_id": str(user_id), "session": google_oauth.fingerprint(session),
    })
    auth, _ = _start(client, intent="link", grant=grant)
    assert f"auth:google:link_grant:{grant}" not in redis.data
    _provider(monkeypatch, issuer, auth)

    response = _callback(client, auth)

    assert response.headers["location"].endswith("/settings?google=connected")
    assert client.cookies["bs_session"] == session
    assert link.await_args.args[1:3] == (user_id, 2)


def test_google_session_stops_working_if_user_becomes_admin(flow):
    client, _, pool = flow
    user_id = uuid4()
    session, _, _ = encode_session(user_id, 1, method="google")
    client.cookies.set("bs_session", session)
    pool.fetchrow.return_value = {"session_version": 1, "role": "admin", "verification_blocked": False}
    assert client.get("/users/me").status_code == 401


@pytest.mark.asyncio
async def test_repository_connects_verified_accounts_and_protects_unique_subjects():
    dsn = os.getenv("GOOGLE_AUTH_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set GOOGLE_AUTH_TEST_DATABASE_URL to a disposable migrated PostgreSQL database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2) as pool:
        subject = str(uuid4())
        owner_email = f"{uuid4()}@example.com"
        other_email = f"{uuid4()}@example.com"
        owner, other = [await pool.fetchval(
            """
            INSERT INTO users (email, first_name, last_name, password_hash, email_verified_at)
            VALUES ($1, 'Test', 'User', 'unused', now()) RETURNING id
            """,
            email,
        ) for email in (owner_email, other_email)]
        profile = google_oauth.GoogleProfile(sub=subject, email=owner_email, picture="https://lh3.googleusercontent.com/first")
        try:
            await connect_identity(pool, owner, 1, profile)
            await connect_identity(pool, owner, 1, profile)
            assert (await find_linked_account(pool, subject))["id"] == owner
            from app.repositories.users import get_user_by_id
            assert (await get_user_by_id(pool, owner))["picture_url"] == profile.picture
            updated_picture = "https://lh3.googleusercontent.com/second"
            assert await mark_linked_login(pool, subject, owner, 1, updated_picture)
            assert (await get_user_by_id(pool, owner))["picture_url"] == updated_picture
            assert not await mark_linked_login(pool, subject, owner, 2)
            assert await pool.fetchval(
                "SELECT last_login_at IS NOT NULL FROM user_identities WHERE provider_subject = $1", subject,
            )
            with pytest.raises(google_oauth.OAuthFailure, match="link_refused_existing_email"):
                await connect_identity(pool, other, 1, profile)
            other_profile = google_oauth.GoogleProfile(sub=subject, email=other_email)
            with pytest.raises(google_oauth.OAuthFailure, match="google_already_connected"):
                await connect_identity(pool, other, 1, other_profile)
            await audit_google_event(
                pool, "login_success", user_id=owner, ip="127.0.0.1", user_agent="Local test", reason=None,
            )
            assert await pool.fetchval(
                "SELECT count(*) FROM auth_events WHERE user_id = $1 AND method = 'google'", owner,
            ) == 1
        finally:
            await pool.execute("DELETE FROM auth_events WHERE user_id = ANY($1::uuid[])", [owner, other])
            await pool.execute("DELETE FROM users WHERE id = ANY($1::uuid[])", [owner, other])
