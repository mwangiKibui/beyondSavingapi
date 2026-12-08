import logging
import secrets
from typing import NamedTuple
from uuid import UUID

import asyncpg
import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.sessions import CSRF_COOKIE, SAFE_METHODS, SESSION_COOKIE, bearer_allowed, decode_session
from app.repositories.users import get_cookie_session_user, get_user_by_id

bearer_scheme = HTTPBearer(auto_error=False)

logger = logging.getLogger(__name__)

_VERIFICATION_RECOVERY_ROUTES = {
    ("GET", "/users/me"),
    ("POST", "/auth/logout"),
    ("POST", "/auth/logout-all"),
    ("POST", "/auth/verify-email/resend"),
}


class EmailVerificationRequired(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=403, detail="Confirm your email address to continue")


class AuthContext(NamedTuple):
    user_id: UUID
    impersonated_by: UUID | None
    imp_session_id: UUID | None
    read_only: bool


async def get_auth_context(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> AuthContext:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing session",
    )
    token = request.cookies.get(SESSION_COOKIE)
    from_cookie = token is not None
    if not from_cookie and credentials is not None and bearer_allowed():
        token = credentials.credentials
    if not token:
        raise unauthorized

    try:
        payload = decode_session(token)
        user_id = UUID(payload["sub"])
        impersonated_by = UUID(payload["impersonated_by"]) if payload.get("impersonated_by") else None
        imp_session_id = UUID(payload["imp_session_id"]) if payload.get("imp_session_id") else None
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise unauthorized from exc

    version = payload.get("sv")
    read_only = bool(payload.get("read_only"))
    if from_cookie and (
        type(version) is not int
        or not isinstance(payload.get("csrf"), str)
        or (impersonated_by is None) != (imp_session_id is None)
    ):
        raise unauthorized
    verification_blocked = False
    if version is not None:
        if pool is None:
            raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE)
        try:
            if impersonated_by is None:
                session = await get_cookie_session_user(pool, user_id)
                if (
                    session is None or session["session_version"] != version
                    or (payload.get("method") == "google" and session["role"] != "user")
                ):
                    raise unauthorized
                verification_blocked = session["verification_blocked"]
            else:
                session = await pool.fetchrow(
                    """
                    SELECT target.session_version, target.role AS target_role,
                           admin.session_version AS admin_version, admin.role AS admin_role
                    FROM impersonation_audit_log audit
                    JOIN users target ON target.id = audit.target_user_id
                    JOIN users admin ON admin.id = audit.admin_id
                    WHERE audit.id = $1 AND target.id = $2 AND admin.id = $3 AND audit.ended_at IS NULL
                    """,
                    imp_session_id, user_id, impersonated_by,
                )
                if (
                    session is None or session["session_version"] != version
                    or session["admin_version"] != payload.get("admin_sv")
                    or session["admin_role"] not in {"admin", "super_admin"}
                    or session["target_role"] != "user"
                ):
                    raise unauthorized
                read_only = read_only or session["admin_role"] != "super_admin"
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Could not validate session")
            raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc

    if from_cookie and request.method not in SAFE_METHODS:
        csrf_cookie = request.cookies.get(CSRF_COOKIE, "")
        csrf_header = request.headers.get("X-CSRF-Token", "")
        if not (
            secrets.compare_digest(csrf_cookie.encode(), payload["csrf"].encode())
            and secrets.compare_digest(csrf_header.encode(), payload["csrf"].encode())
        ):
            raise HTTPException(status_code=403, detail="Invalid CSRF token")

    if verification_blocked and (request.method, request.url.path) not in _VERIFICATION_RECOVERY_ROUTES:
        raise EmailVerificationRequired()

    return AuthContext(user_id, impersonated_by, imp_session_id, read_only)


async def get_current_user_id(
    request: Request, ctx: AuthContext = Depends(get_auth_context)
) -> UUID:
    # The one enforcement point for a read-only impersonation session: every
    # existing resource router already depends on this function, so gating
    # mutating methods here applies everywhere with no per-router changes.
    # GET /users/me and POST /admin/impersonation/end intentionally bypass
    # this by depending on get_auth_context directly instead - neither is
    # "acting on the impersonated user's data".
    if ctx.read_only and request.method not in SAFE_METHODS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This is a read-only support session and cannot make changes",
        )
    return ctx.user_id


async def require_admin(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> UUID:
    if pool is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    # Re-checks the DB rather than trusting a JWT claim, so demoting an
    # admin takes effect immediately rather than waiting for their token
    # to expire.
    user = await get_user_by_id(pool, user_id)
    if user is None or user["role"] not in ("admin", "super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user_id
