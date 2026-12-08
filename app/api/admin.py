import logging
import secrets
from datetime import datetime
from time import time
from uuid import UUID

import asyncpg
import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel

from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import bearer_scheme, get_auth_context, require_admin
from app.core.sessions import (
    ADMIN_SESSION_COOKIE, CSRF_COOKIE, SESSION_COOKIE, bearer_allowed, clear_admin_session,
    decode_session, encode_session, set_session, set_session_cookie,
)
from app.repositories.admin_metrics import get_admin_metrics
from app.repositories.impersonation_audit import (
    create_impersonation_session,
    end_impersonation_session,
)
from app.repositories.users import get_user_by_id, list_users

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


def _require_pool(pool: asyncpg.Pool | None) -> None:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)


class AdminMetricsResponse(BaseModel):
    total_users: int
    total_accounts: int
    accounts_by_institution: list[dict]


@router.get("/metrics", response_model=AdminMetricsResponse)
async def get_metrics(
    admin_id: UUID = Depends(require_admin),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    # require_admin already 503s when pool is None (it needs the pool
    # itself to re-check the caller's role), so pool is guaranteed here.
    return await get_admin_metrics(pool)


class AdminUserListItem(BaseModel):
    id: UUID
    email: str
    first_name: str
    last_name: str
    role: str
    created_at: datetime


class AdminUserListResponse(BaseModel):
    items: list[AdminUserListItem]
    total: int
    page: int
    page_size: int


@router.get("/users", response_model=AdminUserListResponse)
async def get_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    search: str | None = Query(None),
    admin_id: UUID = Depends(require_admin),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    items, total = await list_users(pool, page=page, page_size=page_size, search=search)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


class ImpersonateResponse(BaseModel):
    access_token: str | None = None
    token_type: str | None = None
    read_only: bool


@router.post("/users/{target_user_id}/impersonate", response_model=ImpersonateResponse, response_model_exclude_none=True)
async def impersonate_user(
    target_user_id: UUID,
    request: Request,
    response: Response,
    admin_id: UUID = Depends(require_admin),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    try:
        admin = await get_user_by_id(pool, admin_id)
        target = await get_user_by_id(pool, target_user_id)
        if not admin or admin["role"] not in {"admin", "super_admin"}:
            raise HTTPException(status_code=403, detail="Admin access required")
        if target is None:
            raise HTTPException(status_code=404, detail="User not found")
        if target["role"] != "user":
            raise HTTPException(status_code=409, detail="Cannot impersonate another admin")

        admin_token = request.cookies.get(SESSION_COOKIE)
        admin_claims = decode_session(admin_token) if admin_token else None
        if admin_claims and admin_claims.get("impersonated_by"):
            raise HTTPException(status_code=403, detail="Exit impersonation first")
        read_only = admin["role"] != "super_admin"
        session_id = await create_impersonation_session(pool, admin_id=admin_id, target_user_id=target_user_id)
        token, _, max_age = encode_session(
            target_user_id, target["session_version"],
            csrf=admin_claims["csrf"] if admin_claims else None,
            impersonation={
                "impersonated_by": str(admin_id),
                "admin_sv": admin_claims["sv"] if admin_claims else admin["session_version"],
                "imp_session_id": str(session_id),
                "read_only": read_only,
            },
        )
        if admin_claims:
            set_session_cookie(response, ADMIN_SESSION_COOKIE, admin_token, int(admin_claims["exp"] - time()))
            set_session_cookie(response, SESSION_COOKIE, token, max_age)
        elif bearer_allowed():
            return {"access_token": token, "token_type": "bearer", "read_only": read_only}
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid or missing session") from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Could not start impersonation")
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc

    return {"read_only": read_only}


class EndImpersonationResponse(BaseModel):
    ok: bool = True


@router.post("/impersonation/end", response_model=EndImpersonationResponse)
async def end_impersonation(
    request: Request, response: Response, pool: asyncpg.Pool | None = Depends(get_pool),
) -> EndImpersonationResponse:
    admin_token = request.cookies.get(ADMIN_SESSION_COOKIE)
    try:
        if admin_token is None:
            # Temporary compatibility for development Bearer clients.
            ctx = await get_auth_context(request, await bearer_scheme(request), pool)
            if ctx.imp_session_id is None:
                raise HTTPException(status_code=400, detail="This session is not an impersonation session")
            _require_pool(pool)
            await end_impersonation_session(pool, session_id=ctx.imp_session_id)
            return EndImpersonationResponse()

        _require_pool(pool)
        admin_claims = decode_session(admin_token)
        csrf = admin_claims["csrf"].encode()
        if not (
            secrets.compare_digest(request.cookies.get(CSRF_COOKIE, "").encode(), csrf)
            and secrets.compare_digest(request.headers.get("X-CSRF-Token", "").encode(), csrf)
        ):
            raise HTTPException(status_code=403, detail="Invalid CSRF token")

        admin = await get_user_by_id(pool, UUID(admin_claims["sub"]))
        if (
            admin is None or admin["role"] not in {"admin", "super_admin"}
            or admin["session_version"] != admin_claims.get("sv") or admin_claims.get("impersonated_by")
        ):
            raise HTTPException(status_code=401, detail="Invalid or missing session")

        active_token = request.cookies.get(SESSION_COOKIE)
        if active_token:
            try:
                active = decode_session(active_token)
            except jwt.ExpiredSignatureError:
                active = None
            if active:
                if active.get("impersonated_by") != admin_claims["sub"] or active.get("csrf") != admin_claims["csrf"]:
                    raise HTTPException(status_code=403, detail="Invalid impersonation session")
                await end_impersonation_session(pool, session_id=UUID(active["imp_session_id"]))

        set_session(response, admin_token, admin_claims["csrf"], max(0, int(admin_claims["exp"] - time())))
        clear_admin_session(response)
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid or missing session") from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Could not end impersonation")
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc

    return EndImpersonationResponse()
