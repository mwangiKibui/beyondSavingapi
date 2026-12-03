import logging
import secrets
import smtplib
from datetime import datetime, timedelta, timezone
from typing import Annotated
from unicodedata import category
from uuid import UUID

import asyncpg
import bcrypt
import jwt
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import AfterValidator, BaseModel, EmailStr, Field
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.repositories.password_reset_tokens import (
    consume_password_reset_token,
    create_password_reset_token,
    is_password_reset_token_active,
)
from app.repositories.users import EmailAlreadyExists, create_user, get_user_by_email

from app.services.email import send_password_reset_email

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
INVALID_RESET_LINK = "Invalid or expired reset link"


class SignUpRequest(BaseModel):
    first_name: str = Field(min_length=1)
    last_name: str = Field(min_length=1)
    email: EmailStr
    password: NewPassword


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
    payload: SignUpRequest, pool: asyncpg.Pool | None = Depends(get_pool)
) -> dict:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    password_hash = bcrypt.hashpw(payload.password.encode(), bcrypt.gensalt()).decode()

    try:
        user = await create_user(
            pool,
            email=payload.email,
            first_name=payload.first_name,
            last_name=payload.last_name,
            password_hash=password_hash,
        )
    except EmailAlreadyExists as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Email already registered"
        ) from exc

    return user


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


@router.post("/login", response_model=TokenResponse)
async def login(
    payload: LoginRequest, pool: asyncpg.Pool | None = Depends(get_pool)
) -> TokenResponse:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    invalid_credentials = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password"
    )

    user = await get_user_by_email(pool, payload.email)
    if user is None or not bcrypt.checkpw(
        payload.password.encode(), user["password_hash"].encode()
    ):
        # Same error either way - never reveal whether the email is registered.
        raise invalid_credentials

    settings = get_settings()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=settings.jwt_expires_minutes)
    token = jwt.encode(
        {"sub": str(user["id"]), "exp": expires_at},
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )

    return TokenResponse(access_token=token)


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetResponse(BaseModel):
    message: str


RESET_MESSAGE = "If an account exists for that email, a password reset link has been sent."


@router.post("/password-reset", response_model=PasswordResetResponse)
async def request_password_reset(
    payload: PasswordResetRequest, pool: asyncpg.Pool | None = Depends(get_pool)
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
        try:
            await run_in_threadpool(send_password_reset_email, settings, user["email"], reset_link)
        except (OSError, smtplib.SMTPException, RuntimeError) as exc:
            # Keep the public response identical and avoid logging credentials or reset links.
            logger.error("Password reset email delivery failed: %s", type(exc).__name__)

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
    payload: PasswordResetConfirmRequest, pool: asyncpg.Pool | None = Depends(get_pool)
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

    return PasswordResetResponse(message="Your password has been reset. You can now log in.")
