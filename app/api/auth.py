import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated
from unicodedata import category
from uuid import UUID

import asyncpg
import bcrypt
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from pydantic import AfterValidator, BaseModel, EmailStr, Field, StrictBool
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE, LegalConsentConflict
from app.core.login_limits import LoginRateLimited, check_login_limit, clear_failed_logins
from app.core.request_metadata import request_metadata
from app.core.security import AuthContext, get_auth_context
from app.core.sessions import bearer_allowed, clear_admin_session, clear_session, encode_session, set_session
from app.repositories.email_verification import (
    VerificationRateLimited, consume_verification_token, issue_verification_token,
)
from app.repositories.impersonation_audit import end_impersonation_session
from app.repositories.legal import LegalDocumentsChanged, LegalDocumentsUnavailable
from app.repositories.password_reset_tokens import (
    consume_password_reset_token,
    create_password_reset_token,
    is_password_reset_token_active,
)
from app.repositories.users import EmailAlreadyExists, bump_session_version, create_user, get_user_by_email

from app.services.email import send_password_reset_email, send_verification_email
from app.services.email.sender import deliver_account_email

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


def validate_new_password(password: str) -> str:
    if len(password.encode("utf-8")) > 72:
        raise ValueError("Password is too long")
    for character_type, label in (("Lu", "an uppercase letter"), ("Ll", "a lowercase letter"), ("Nd", "a number")):
        if not any(category(character) == character_type for character in password):
            raise ValueError(f"Password must have {label}")
    return password


NewPassword = Annotated[str, Field(min_length=8, max_length=72), AfterValidator(validate_new_password)]
DUMMY_PASSWORD_HASH = b"$2b$12$U9lJOp2c/e3./Ccdxpo7TOl4GCv9G2MDM8wRx/vebDfxq88HqSD66"
INVALID_RESET_LINK = "Invalid or expired reset link"


class SignUpRequest(BaseModel):
    first_name: str = Field(min_length=1)
    last_name: str = Field(min_length=1)
    email: EmailStr
    password: NewPassword
    accept_terms: StrictBool
    document_ids: list[UUID] | None = Field(default=None, min_length=2, max_length=2)


class UserResponse(BaseModel):
    id: UUID
    email: str
    first_name: str
    last_name: str
    default_currency: str
    near_threshold: float
    created_at: datetime


@router.post("/signup", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def signup(
    payload: SignUpRequest, request: Request, response: Response, background_tasks: BackgroundTasks, pool: asyncpg.Pool | None = Depends(get_pool)
) -> dict:
    if not payload.accept_terms:
        raise HTTPException(status_code=422, detail="Accept the Terms and Privacy Policy to create your account")
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    password_hash = (await run_in_threadpool(bcrypt.hashpw, payload.password.encode(), bcrypt.gensalt())).decode()

    ip, user_agent = request_metadata(request)
    try:
        user = await create_user(
            pool,
            email=payload.email,
            first_name=payload.first_name,
            last_name=payload.last_name,
            password_hash=password_hash,
            consent_document_ids=payload.document_ids,
            ip=ip,
            user_agent=user_agent,
        )
    except LegalDocumentsChanged as exc:
        raise LegalConsentConflict() from exc
    except LegalDocumentsUnavailable as exc:
        logger.error("Current legal documents unavailable at sign-up")
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc
    except EmailAlreadyExists as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Email already registered"
        ) from exc
    except Exception as exc:
        logger.exception("Could not create user")
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc

    try:
        await _queue_verification_email(pool, user["id"], background_tasks)
    except Exception:
        logger.exception("Could not prepare verification email for new user %s", user["id"])

    clear_admin_session(response)
    set_session(response, *encode_session(user["id"], user["session_version"]))
    return user


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


@router.post("/login")
async def login(
    payload: LoginRequest, request: Request, response: Response, pool: asyncpg.Pool | None = Depends(get_pool)
) -> dict:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    try:
        ip = request.client.host if request.client else "unknown"
        await check_login_limit(ip, payload.email)
        user = await get_user_by_email(pool, payload.email)
        password = payload.password.encode()
        password_hash = user["password_hash"].encode() if user else DUMMY_PASSWORD_HASH
        matches = len(password) <= 72 and await run_in_threadpool(bcrypt.checkpw, password, password_hash)
        if user is None or not matches:
            raise HTTPException(status_code=401, detail="Invalid email or password")
        await clear_failed_logins(payload.email)
    except LoginRateLimited as exc:
        raise HTTPException(status_code=429, detail="Too many sign-in attempts. Try again later.") from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Could not complete sign-in")
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc

    token, csrf, max_age = encode_session(user["id"], user["session_version"])
    clear_admin_session(response)
    set_session(response, token, csrf, max_age)
    if bearer_allowed():
        return {"access_token": token, "token_type": "bearer"}
    return {"ok": True}


@router.post("/logout", status_code=204)
async def logout(
    response: Response, ctx: AuthContext = Depends(get_auth_context),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> None:
    if ctx.imp_session_id is not None:
        try:
            await end_impersonation_session(pool, session_id=ctx.imp_session_id)
        except Exception as exc:
            logger.exception("Could not end impersonation at logout")
            raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc
    clear_session(response)


@router.post("/logout-all", status_code=204)
async def logout_all(
    response: Response, ctx: AuthContext = Depends(get_auth_context),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> None:
    if ctx.impersonated_by is not None:
        raise HTTPException(status_code=403, detail="Exit impersonation first")
    if pool is None:
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE)
    try:
        await bump_session_version(pool, ctx.user_id)
    except Exception as exc:
        logger.exception("Could not end all sessions")
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc
    clear_session(response)


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetResponse(BaseModel):
    message: str


RESET_MESSAGE = "If an account exists for that email, a password reset link has been sent."


@router.post("/password-reset", response_model=PasswordResetResponse)
async def request_password_reset(
    payload: PasswordResetRequest, background_tasks: BackgroundTasks, pool: asyncpg.Pool | None = Depends(get_pool)
) -> PasswordResetResponse:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    # Same response either way - never reveal whether the email is registered.
    user = await get_user_by_email(pool, payload.email)
    if user is not None:
        settings = get_settings()
        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        await create_password_reset_token(
            pool, user_id=user["id"], token=token, expires_at=expires_at
        )
        reset_link = f"{settings.frontend_url.rstrip('/')}/reset-password?token={token}"
        background_tasks.add_task(deliver_account_email, send_password_reset_email, settings, user["email"], reset_link)

    return PasswordResetResponse(message=RESET_MESSAGE)


class PasswordResetTokenRequest(BaseModel):
    token: str = Field(min_length=1)


@router.post("/password-reset/validate", status_code=status.HTTP_204_NO_CONTENT)
async def validate_password_reset(
    payload: PasswordResetTokenRequest, pool: asyncpg.Pool | None = Depends(get_pool)
) -> Response:
    if pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)

    if not await is_password_reset_token_active(pool, token=payload.token):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_RESET_LINK)

    return Response(status_code=status.HTTP_204_NO_CONTENT, headers={"Cache-Control": "no-store"})


class PasswordResetConfirmRequest(PasswordResetTokenRequest):
    new_password: NewPassword


@router.post("/password-reset/confirm", response_model=PasswordResetResponse)
async def confirm_password_reset(
    payload: PasswordResetConfirmRequest, response: Response, pool: asyncpg.Pool | None = Depends(get_pool)
) -> PasswordResetResponse:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    new_password_hash = bcrypt.hashpw(payload.new_password.encode(), bcrypt.gensalt()).decode()
    valid = await consume_password_reset_token(
        pool, token=payload.token, new_password_hash=new_password_hash
    )
    if not valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_RESET_LINK
        )

    clear_session(response)
    return PasswordResetResponse(message="Your password has been reset. You can now log in.")


async def _queue_verification_email(
    pool: asyncpg.Pool, user_id: UUID, background_tasks: BackgroundTasks,
) -> None:
    issued = await issue_verification_token(pool, user_id)
    if issued is None:
        return
    recipient, token = issued
    settings = get_settings()
    link = f"{settings.frontend_url.rstrip('/')}/verify-email?token={token}"
    background_tasks.add_task(deliver_account_email, send_verification_email, settings, recipient, link)


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=1, max_length=128)


@router.post("/verify-email", status_code=204)
async def verify_email(
    payload: VerifyEmailRequest, pool: asyncpg.Pool | None = Depends(get_pool),
) -> None:
    if pool is None:
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE)
    try:
        verified = await consume_verification_token(pool, payload.token)
    except Exception as exc:
        logger.exception("Could not complete email verification")
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc

    if not verified:
        raise HTTPException(status_code=400, detail="This link has expired or has already been used")


@router.post("/verify-email/resend", status_code=204)
async def resend_verification_email(
    background_tasks: BackgroundTasks,
    ctx: AuthContext = Depends(get_auth_context),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> None:
    if ctx.impersonated_by is not None:
        raise HTTPException(status_code=403, detail="Exit impersonation first")
    if pool is None:
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE)
    try:
        await _queue_verification_email(pool, ctx.user_id, background_tasks)
    except VerificationRateLimited as exc:
        raise HTTPException(status_code=429, detail="Too many confirmation emails. Try again later.") from exc
    except Exception as exc:
        logger.exception("Could not prepare verification email for user %s", ctx.user_id)
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc
