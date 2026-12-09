import logging
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool

from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import get_current_user_id
from app.services import phone_contacts
from app.services.sms import SMSUnavailable

router = APIRouter(prefix="/me", tags=["phone"])
logger = logging.getLogger(__name__)


class PhoneState(BaseModel):
    phone: str | None
    verified: bool
    sms_opt_in: bool


class PhoneInput(BaseModel):
    phone: str = Field(max_length=40)


class CodeInput(BaseModel):
    code: str = Field(pattern=r"^[0-9]{6}$")


class ConsentInput(BaseModel):
    opt_in: StrictBool


@asynccontextmanager
async def phone_errors():
    try:
        yield
    except phone_contacts.PhoneError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except SMSUnavailable:
        raise HTTPException(503, "Could not send the verification code. Please try again later.") from None
    except asyncpg.UniqueViolationError as exc:
        if exc.constraint_name == "users_verified_mobile":
            raise HTTPException(409, "That phone number is already verified on another account.") from None
        logger.error("Unexpected phone verification uniqueness constraint: %s", exc.constraint_name)
        raise HTTPException(500, GENERIC_ERROR_MESSAGE) from None
    except Exception as exc:
        logger.error("Phone operation failed (%s)", type(exc).__name__)
        raise HTTPException(500, GENERIC_ERROR_MESSAGE) from None


@router.get("/phone", response_model=PhoneState)
async def get_phone(user_id: UUID = Depends(get_current_user_id), pool=Depends(get_pool)):
    async with phone_errors():
        return await phone_contacts.contact(pool, user_id)


@router.put("/phone", response_model=PhoneState)
async def set_phone(body: PhoneInput, user_id: UUID = Depends(get_current_user_id), pool=Depends(get_pool)):
    async with phone_errors():
        return await phone_contacts.request_code(pool, user_id, body.phone)


@router.post("/phone/verify", response_model=PhoneState)
async def verify_phone(body: CodeInput, user_id: UUID = Depends(get_current_user_id), pool=Depends(get_pool)):
    async with phone_errors():
        return await phone_contacts.verify_code(pool, user_id, body.code)


@router.put("/sms-consent", response_model=PhoneState)
async def set_sms_consent(body: ConsentInput, user_id: UUID = Depends(get_current_user_id), pool=Depends(get_pool)):
    async with phone_errors():
        return await phone_contacts.set_consent(pool, user_id, body.opt_in)


@router.delete("/phone", response_model=PhoneState)
async def delete_phone(user_id: UUID = Depends(get_current_user_id), pool=Depends(get_pool)):
    async with phone_errors():
        return await phone_contacts.remove_phone(pool, user_id)
