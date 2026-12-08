import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID

import jwt
from fastapi import Response

from app.core.config import get_settings

SESSION_COOKIE = "bs_session"
CSRF_COOKIE = "bs_csrf"
ADMIN_SESSION_COOKIE = "bs_admin_session"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def bearer_allowed() -> bool:
    settings = get_settings()
    return settings.app_env in {"development", "test"} and settings.auth_allow_bearer


def encode_session(
    user_id: UUID, version: int, *, impersonation: dict | None = None, csrf: str | None = None,
    method: str = "password",
) -> tuple[str, str, int]:
    settings = get_settings()
    minutes = settings.jwt_expires_minutes if impersonation is None else settings.jwt_impersonation_expires_minutes
    csrf = csrf or secrets.token_urlsafe(32)
    claims = {
        "sub": str(user_id),
        "method": method,
        "sv": version,
        "csrf": csrf,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=minutes),
    }
    if impersonation is not None:
        claims.update(impersonation)
    token = jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return token, csrf, minutes * 60


def decode_session(token: str) -> dict:
    settings = get_settings()
    return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm], options={"require": ["sub", "exp"]})


def set_session_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name, value, max_age=max_age, path="/", samesite="lax",
        secure=get_settings().app_env != "development",
        httponly=name != CSRF_COOKIE,
    )
    response.headers["Cache-Control"] = "no-store"


def set_session(response: Response, token: str, csrf: str, max_age: int) -> None:
    set_session_cookie(response, SESSION_COOKIE, token, max_age)
    set_session_cookie(response, CSRF_COOKIE, csrf, max_age)


def clear_session(response: Response) -> None:
    for name in (SESSION_COOKIE, CSRF_COOKIE, ADMIN_SESSION_COOKIE):
        set_session_cookie(response, name, "", 0)


def clear_admin_session(response: Response) -> None:
    set_session_cookie(response, ADMIN_SESSION_COOKIE, "", 0)
