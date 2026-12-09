import base64
import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
import requests
from cachecontrol import CacheControl
from cachecontrol.cache import DictCache
from google.auth import exceptions as google_errors
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token
from pydantic import BaseModel, EmailStr, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.core.config import Settings
from app.core.redis import get_redis

GOOGLE_SCOPE = "openid email profile"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
OAUTH_COOKIE = "bs_oauth"
PENDING_COOKIE = "bs_google_pending"
OAUTH_TTL = 600
_LOCAL_DESTINATIONS = frozenset({
    "/dashboard", "/accounts", "/transactions", "/uploads", "/planner", "/loans", "/reports",
    "/settings", "/notifications",
})
_OPAQUE_KEY = re.compile(r"[a-zA-Z0-9_-]{43}")
_certificate_cache = DictCache()


class OAuthFailure(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class GoogleProfile(BaseModel):
    sub: str = Field(min_length=1, max_length=255)
    email: EmailStr
    picture: str | None = None
    given_name: str = Field(default="", max_length=255)
    family_name: str = Field(default="", max_length=255)
    hd: str | None = Field(default=None, max_length=253)

    @property
    def google_vouches(self) -> bool:
        return self.email.lower().endswith("@gmail.com") or bool(self.hd)


class Authorization(BaseModel):
    nonce: str
    verifier: str
    intent: Literal["signin", "link"]
    next_path: str
    link_user_id: str | None = None
    link_session: str | None = None


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
        raise OAuthFailure("invalid_config")
    return parts.scheme, parts.netloc


def validate_config(settings: Settings) -> None:
    if not (settings.google_client_id and settings.google_client_secret and settings.google_redirect_uri):
        raise OAuthFailure("google_unavailable")
    origin = _origin(settings.frontend_url)
    frontend = urlsplit(settings.frontend_url)
    redirect = urlsplit(settings.google_redirect_uri)
    if (
        frontend.path not in {"", "/"} or frontend.query or frontend.fragment
        or _origin(settings.google_redirect_uri) != origin
        or redirect.path != "/api/backend/auth/google/callback"
        or redirect.query or redirect.fragment
        or (origin[0] != "https" and settings.app_env not in {"development", "test"})
    ):
        raise OAuthFailure("invalid_config")


def allowed_destination(value: str | None) -> str:
    if value is None:
        return "/dashboard"
    if value not in _LOCAL_DESTINATIONS:
        raise OAuthFailure("invalid_next")
    return value


def random_key() -> str:
    return secrets.token_urlsafe(32)


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def store_once(namespace: str, key: str, payload: str) -> None:
    if not await get_redis().set(f"auth:google:{namespace}:{key}", payload, ex=OAUTH_TTL, nx=True):
        raise OAuthFailure("redis_key_conflict")


async def read_pending_ticket(key: str) -> str | None:
    if not _OPAQUE_KEY.fullmatch(key):
        return None
    return await get_redis().get(f"auth:google:pending:{key}")


async def consume_once(namespace: str, key: str) -> str | None:
    if not _OPAQUE_KEY.fullmatch(key):
        return None
    return await get_redis().getdel(f"auth:google:{namespace}:{key}")


async def create_link_grant(user_id: str, session_token: str) -> str:
    """Create a one-time redirect grant after the caller verifies the user's password."""
    grant = random_key()
    await store_once("link_grant", grant, json.dumps({"user_id": user_id, "session": fingerprint(session_token)}))
    return grant


def sign_browser_binding(settings: Settings, purpose: str, value: str) -> str:
    return jwt.encode(
        {"aud": purpose, "value": value, "exp": datetime.now(timezone.utc) + timedelta(seconds=OAUTH_TTL)},
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )


def browser_matches(settings: Settings, purpose: str, signed_value: str, value: str) -> bool:
    if not _OPAQUE_KEY.fullmatch(value):
        return False
    try:
        payload = jwt.decode(
            signed_value, settings.jwt_secret, algorithms=[settings.jwt_algorithm], audience=purpose,
            options={"require": ["exp", "aud", "value"]},
        )
    except jwt.PyJWTError:
        return False
    bound = payload.get("value")
    return isinstance(bound, str) and secrets.compare_digest(bound.encode(), value.encode())


def authorization_url(settings: Settings, state: str, authorization: Authorization) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(authorization.verifier.encode()).digest()).decode().rstrip("=")
    return GOOGLE_AUTH_URL + "?" + urlencode({
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": GOOGLE_SCOPE,
        "state": state,
        "nonce": authorization.nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "online",
        "prompt": "select_account",
    })


def _read_google_claims(raw_token: str, client_id: str) -> dict:
    with CacheControl(requests.Session(), cache=_certificate_cache) as session:
        request = GoogleRequest(session=session)
        return id_token.verify_oauth2_token(
            raw_token, lambda url, **kwargs: request(url, timeout=5, **kwargs),
            audience=client_id, clock_skew_in_seconds=10,
        )


def _validated_profile(claims: dict, client_id: str, nonce: str) -> GoogleProfile:
    returned_nonce = claims.get("nonce")
    if not isinstance(returned_nonce, str) or not secrets.compare_digest(returned_nonce.encode(), nonce.encode()):
        raise OAuthFailure("invalid_nonce")
    if "azp" in claims and claims["azp"] != client_id:
        raise OAuthFailure("invalid_azp")
    if claims.get("email_verified") is not True:
        raise OAuthFailure("unverified_google_email")
    try:
        return GoogleProfile.model_validate(claims)
    except ValidationError as exc:
        raise OAuthFailure("invalid_google_profile") from exc


async def exchange_code(settings: Settings, code: str, authorization: Authorization) -> GoogleProfile:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(GOOGLE_TOKEN_URL, data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "code_verifier": authorization.verifier,
                "redirect_uri": settings.google_redirect_uri,
                "grant_type": "authorization_code",
            })
            response.raise_for_status()
            token = response.json()["id_token"]
            if not isinstance(token, str):
                raise ValueError("Invalid ID token")
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        raise OAuthFailure("token_exchange_failed") from exc

    try:
        claims = await run_in_threadpool(_read_google_claims, token, settings.google_client_id)
    except (ValueError, google_errors.GoogleAuthError, requests.RequestException) as exc:
        raise OAuthFailure("invalid_id_token") from exc

    return _validated_profile(claims, settings.google_client_id, authorization.nonce)
