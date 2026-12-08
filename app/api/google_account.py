import logging
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal
from urllib.parse import urlencode
from uuid import UUID

import asyncpg
import bcrypt
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool
from starlette.concurrency import run_in_threadpool

from app.api.auth import DUMMY_PASSWORD_HASH, NewPassword, _queue_verification_email
from app.api.google_auth import _audit
from app.core.config import get_settings
from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE, LegalConsentConflict
from app.core.login_limits import LoginRateLimited, check_login_limit, clear_failed_logins
from app.core.request_metadata import request_metadata
from app.core.security import get_current_user_id
from app.core.sessions import SESSION_COOKIE, clear_admin_session, decode_session, encode_session, set_session, set_session_cookie
from app.repositories.email_verification import VerificationRateLimited
from app.repositories.google_auth import connect_identity, disconnect_identity, google_connection
from app.repositories.legal import LegalDocumentsChanged
from app.repositories.users import EmailAlreadyExists, create_user, get_user_by_email, get_user_by_id
from app.services.email import send_google_connection_email
from app.services.email.sender import deliver_account_email
from app.services.google_oauth import (
    PENDING_COOKIE, GoogleProfile, OAuthFailure, allowed_destination, browser_matches,
    consume_once, create_link_grant, read_pending_ticket, validate_config,
)

router = APIRouter(tags=["auth"])
logger = logging.getLogger(__name__)
EXPIRED_TICKET = "This Google sign-in link expired. Start again."


class PendingAccount(GoogleProfile):
    intent: Literal["signup", "connect"]
    user_id: UUID | None = None
    next_path: str


class TicketRequest(BaseModel):
    ticket: str = Field(min_length=43, max_length=43)


class GoogleSignup(TicketRequest):
    first_name: str = Field(min_length=1, max_length=255)
    last_name: str = Field(min_length=1, max_length=255)
    password: NewPassword
    accept_terms: StrictBool
    document_ids: list[UUID] = Field(min_length=2, max_length=2)


class PasswordRequest(BaseModel):
    password: str = Field(min_length=1, max_length=72)


class ConnectRequest(TicketRequest, PasswordRequest):
    pass


class GoogleConnection(BaseModel):
    email: str
    linked_at: datetime
    last_login_at: datetime | None


class SignInMethods(BaseModel):
    password: bool = True
    google_available: bool
    google: GoogleConnection | None


def _require_pool(pool: asyncpg.Pool | None) -> asyncpg.Pool:
    if pool is None:
        raise HTTPException(503, GENERIC_ERROR_MESSAGE)
    return pool


def _google_enabled() -> bool:
    try:
        validate_config(get_settings())
    except (OAuthFailure, ValueError):
        return False
    return True


@asynccontextmanager
async def _account_operation():
    try:
        yield
    except HTTPException:
        raise
    except LegalDocumentsChanged as exc:
        raise LegalConsentConflict() from exc
    except EmailAlreadyExists as exc:
        raise HTTPException(409, "This email is already registered. Start Google sign-in again.") from exc
    except VerificationRateLimited as exc:
        raise HTTPException(429, "Too many confirmation emails. Try again later.") from exc
    except LoginRateLimited as exc:
        raise HTTPException(429, "Too many sign-in attempts. Try again later.") from exc
    except OAuthFailure as exc:
        if exc.reason == "local_email_unverified":
            raise HTTPException(403, "Confirm your Centrail email before connecting Google.") from exc
        if exc.reason in {"google_already_connected", "link_refused_existing_email"}:
            raise HTTPException(409, "This Google account is already associated with a Centrail account.") from exc
        raise HTTPException(409, "Your account changed. Start again.") from exc
    except Exception as exc:
        logger.warning("Google account operation failed: %s", type(exc).__name__)
        raise HTTPException(503, GENERIC_ERROR_MESSAGE) from exc


async def _pending(request: Request, ticket: str, *, intent: str | None = None) -> PendingAccount:
    if not browser_matches(get_settings(), PENDING_COOKIE, request.cookies.get(PENDING_COOKIE, ""), ticket):
        raise HTTPException(410, EXPIRED_TICKET)
    data = await read_pending_ticket(ticket)
    if data is None:
        raise HTTPException(410, EXPIRED_TICKET)
    pending = PendingAccount.model_validate_json(data)
    if intent is not None and pending.intent != intent:
        raise HTTPException(410, EXPIRED_TICKET)
    return pending


async def _claim(ticket: str) -> None:
    if await consume_once("pending", ticket) is None:
        raise HTTPException(410, EXPIRED_TICKET)


async def _password_account(pool: asyncpg.Pool, request: Request, email: str, password: str) -> dict:
    ip, _ = request_metadata(request)
    await check_login_limit(ip or "unknown", email)
    account = await get_user_by_email(pool, email)
    encoded = password.encode()
    password_hash = account["password_hash"].encode() if account else DUMMY_PASSWORD_HASH
    valid = len(encoded) <= 72 and await run_in_threadpool(bcrypt.checkpw, encoded, password_hash)
    if account is None or not valid:
        await _audit(pool, request, "login_failed", reason="invalid_password")
        raise HTTPException(401, "Incorrect password")
    await clear_failed_logins(email)
    return account


def _finish(response: Response, user_id: UUID, version: int) -> None:
    clear_admin_session(response)
    set_session(response, *encode_session(user_id, version, method="google"))
    set_session_cookie(response, PENDING_COOKIE, "", 0)


@router.get("/auth/google/availability")
async def availability(response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return {"enabled": _google_enabled()}


@router.get("/auth/google/pending/{ticket}")
async def pending_profile(ticket: str, request: Request, response: Response) -> dict:
    async with _account_operation():
        pending = await _pending(request, ticket)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return pending.model_dump(include={"email", "given_name", "family_name", "intent"})


@router.post("/auth/google/complete-signup", status_code=201)
async def complete_signup(
    payload: GoogleSignup, request: Request, response: Response, background: BackgroundTasks,
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    if not payload.accept_terms:
        raise HTTPException(422, "Accept the Terms and Privacy Policy to create your account")
    first_name, last_name = payload.first_name.strip(), payload.last_name.strip()
    if not first_name or not last_name:
        raise HTTPException(422, "Enter your first and last name")

    pool = _require_pool(pool)
    async with _account_operation():
        pending = await _pending(request, payload.ticket, intent="signup")
        ip, user_agent = request_metadata(request)
        hashed = await run_in_threadpool(bcrypt.hashpw, payload.password.encode(), bcrypt.gensalt())
        # The database enforces uniqueness on both email and Google subject.
        # Consume after success so a stale consent version can be reviewed and retried.
        user = await create_user(
            pool, email=pending.email, first_name=first_name, last_name=last_name, password_hash=hashed.decode(),
            consent_document_ids=payload.document_ids, ip=ip, user_agent=user_agent, google=pending,
        )
        try:
            await consume_once("pending", payload.ticket)
            if not pending.google_vouches:
                await _queue_verification_email(pool, user["id"], background)
        except Exception:
            logger.warning("Could not finish Google sign-up follow-up for user %s", user["id"])

    await _audit(pool, request, "identity_linked", user_id=user["id"])
    _finish(response, user["id"], user["session_version"])
    return {"next": allowed_destination(pending.next_path) if pending.google_vouches else "/check-email"}


async def _connect_account(pool: asyncpg.Pool, request: Request, payload: ConnectRequest):
    pending = await _pending(request, payload.ticket, intent="connect")
    account = await _password_account(pool, request, pending.email, payload.password)
    if account["id"] != pending.user_id:
        raise HTTPException(410, EXPIRED_TICKET)
    user = await get_user_by_id(pool, account["id"])
    if user is None or user["role"] != "user":
        await _audit(pool, request, "link_refused_admin", user_id=account["id"])
        raise HTTPException(403, "Use your password to sign in to this account.")
    return pending, account, user


@router.post("/auth/google/connect")
async def connect(
    payload: ConnectRequest, request: Request, response: Response, background: BackgroundTasks,
    pool: asyncpg.Pool | None = Depends(get_pool),
):
    pool = _require_pool(pool)
    async with _account_operation():
        pending, account, user = await _connect_account(pool, request, payload)
        if not user["email_verified"]:
            return JSONResponse(
                status_code=403, content={"code": "email_unverified", "detail": "Confirm your Centrail email before connecting Google."},
            )
        await _claim(payload.ticket)
        email = await connect_identity(pool, account["id"], account["session_version"], pending, sign_in=True)

    if email:
        await _audit(pool, request, "identity_linked", user_id=account["id"])
        background.add_task(deliver_account_email, send_google_connection_email, get_settings(), email, "connected")
    _finish(response, account["id"], account["session_version"])
    return {"next": allowed_destination(pending.next_path)}


@router.post("/auth/google/connect/resend", status_code=204)
async def resend_link_email(
    payload: ConnectRequest, request: Request, background: BackgroundTasks,
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> None:
    pool = _require_pool(pool)
    async with _account_operation():
        _, account, _ = await _connect_account(pool, request, payload)
        await _queue_verification_email(pool, account["id"], background)


async def _settings_user(pool: asyncpg.Pool, request: Request, user_id: UUID) -> dict:
    user = await get_user_by_id(pool, user_id)
    if not user or user["role"] != "user":
        raise HTTPException(403, "Google sign-in is available for personal accounts only.")
    # Google connection changes apply only to the account owner.
    token = request.cookies.get(SESSION_COOKIE)
    if not token or decode_session(token).get("impersonated_by"):
        raise HTTPException(403, "Exit impersonation to manage sign-in methods.")
    return user


@router.get("/me/sign-in-methods", response_model=SignInMethods)
async def sign_in_methods(
    request: Request, user_id: UUID = Depends(get_current_user_id), pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    pool = _require_pool(pool)
    async with _account_operation():
        await _settings_user(pool, request, user_id)
        return {"google_available": _google_enabled(), "google": await google_connection(pool, user_id)}


@router.post("/me/google/connect-start")
async def connect_start(
    payload: PasswordRequest, request: Request, user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    pool = _require_pool(pool)
    async with _account_operation():
        if not _google_enabled():
            raise HTTPException(503, "Google sign-in is unavailable.")
        user = await _settings_user(pool, request, user_id)
        account = await _password_account(pool, request, user["email"], payload.password)
        if account["id"] != user_id or account["session_version"] != user["session_version"]:
            raise HTTPException(409, "Your account changed. Start again.")
        if not user["email_verified"]:
            raise OAuthFailure("local_email_unverified")
        grant = await create_link_grant(str(user_id), request.cookies[SESSION_COOKIE])

    return {"url": "/api/backend/auth/google/start?" + urlencode({"intent": "link", "grant": grant})}


@router.delete("/me/google", status_code=204)
async def disconnect(
    payload: PasswordRequest, request: Request, response: Response, background: BackgroundTasks,
    user_id: UUID = Depends(get_current_user_id), pool: asyncpg.Pool | None = Depends(get_pool),
) -> None:
    pool = _require_pool(pool)
    async with _account_operation():
        user = await _settings_user(pool, request, user_id)
        account = await _password_account(pool, request, user["email"], payload.password)
        if account["id"] != user_id or account["session_version"] != user["session_version"]:
            raise HTTPException(409, "Your account changed. Start again.")
        version = await disconnect_identity(pool, user_id, account["session_version"])

    if version is not None:
        await _audit(pool, request, "identity_unlinked", user_id=user_id)
        set_session(response, *encode_session(user_id, version))
        background.add_task(
            deliver_account_email, send_google_connection_email, get_settings(), user["email"], "disconnected",
        )
