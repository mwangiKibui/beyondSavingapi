import logging
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api.accounts import Currency
from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import get_current_user_id
from app.repositories.loan_creation import CurrencyMismatch, LoanSourceNotFound, create_loan

logger = logging.getLogger(__name__)
router = APIRouter(tags=["loans"])

Money = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]
Name = Annotated[str, Field(min_length=1, max_length=100)]
Frequency = Literal["daily", "weekly", "fortnightly", "monthly", "quarterly", "yearly", "once"]


class CreateLoanRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    kind: Literal["loan", "overdraft"] = "loan"
    name: Name
    institution_id: UUID | None = None
    lender_other: Name | None = None
    currency: Currency | None = None
    amount: Money
    interest_rate: Decimal | None = Field(default=None, ge=0, max_digits=6, decimal_places=3)
    interest_method: Literal["flat", "reducing"] | None = None
    instalment: Money | None = None
    repayment_frequency: Frequency | None = None
    repayment_day_of_month: int | None = Field(default=None, ge=1, le=31)
    repayment_weekday: int | None = Field(default=None, ge=1, le=7)
    repayment_date: date | None = None
    starts_on: date | None = None
    ends_on: date | None = None
    linked_account_id: UUID | None = None
    linked_sub_ledger_id: UUID | None = None

    @model_validator(mode="after")
    def check_terms(self):
        if (self.institution_id is None) == (self.lender_other is None):
            raise ValueError("Choose a lender from the directory or enter the lender's name.")
        if self.interest_method is not None and self.interest_rate is None:
            raise ValueError("Enter an interest rate for the selected interest method.")
        if self.starts_on and self.ends_on and self.ends_on < self.starts_on:
            raise ValueError("The end date must be on or after the start date.")
        if self.repayment_day_of_month and self.repayment_frequency not in ("monthly", "quarterly"):
            raise ValueError("A repayment day of the month requires monthly or quarterly repayments.")
        if self.repayment_weekday and self.repayment_frequency not in ("weekly", "fortnightly"):
            raise ValueError("A repayment weekday requires weekly or fortnightly repayments.")
        if self.repayment_date and self.repayment_frequency not in ("yearly", "once"):
            raise ValueError("A repayment date requires yearly or one-time repayment.")
        return self


class CreatedLoan(CreateLoanRequest):
    id: UUID
    currency: Currency
    status: Literal["active", "paid_off", "closed"]
    ledger_account_id: UUID | None


@router.post("/loans", response_model=CreatedLoan, status_code=status.HTTP_201_CREATED)
async def create_loan_endpoint(
    payload: CreateLoanRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
):
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE)
    try:
        return await create_loan(pool, user_id=user_id, **payload.model_dump())
    except LoanSourceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CurrencyMismatch as exc:
        raise HTTPException(status_code=422, detail="Use the linked account's currency.") from exc
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error creating loan for user %s", user_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None
