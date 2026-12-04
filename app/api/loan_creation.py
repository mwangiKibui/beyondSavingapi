import logging
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError, computed_field, field_validator, model_validator

from app.api.accounts import Currency
from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import get_current_user_id
from app.repositories.loan_creation import (
    CurrencyMismatch, FulizaAccountMismatch, FulizaAlreadyTracked, LoanSectionAlreadyTracked, LoanSourceNotFound, create_loan, get_loan_terms, save_loan_terms,
)
from app.repositories.loans import final_scheduled_payment_date

logger = logging.getLogger(__name__)
router = APIRouter(tags=["loans"])

Money = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]
Name = Annotated[str, Field(min_length=1, max_length=100)]
Frequency = Literal["daily", "weekly", "fortnightly", "monthly", "quarterly", "yearly", "once"]
TrackingMode = Literal["new", "existing"]
LoanStatus = Literal["active", "paid_off", "closed"]


class OptionalLoanTerms(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: Name | None = None
    institution_id: UUID | None = None
    lender_other: Name | None = None
    interest_rate: Decimal | None = Field(default=None, ge=0, max_digits=6, decimal_places=3)
    interest_method: Literal["flat", "reducing"] | None = None
    total_to_repay: Money | None = Field(
        default=None, description="Contractual total for the loan, including agreed interest and fees.",
    )
    instalment: Money | None = None
    repayment_frequency: Frequency | None = None
    repayment_day_of_month: int | None = Field(default=None, ge=1, le=31)
    repayment_weekday: int | None = Field(default=None, ge=1, le=7)
    repayment_date: date | None = None
    opening_balance: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=2)
    opening_balance_date: date | None = Field(default=None, description="The opening balance includes activity through this date.")
    next_payment_on: date | None = Field(default=None, description="Anchor date for the first scheduled payment being tracked.")
    payments_remaining: int | None = Field(
        default=None, ge=1, le=1200, description="Number of scheduled payments counted from next_payment_on, inclusive.",
    )
    starts_on: date | None = None
    ends_on: date | None = None

    @field_validator("name", mode="before")
    @classmethod
    def blank_name_as_none(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value


class CreateLoanRequest(OptionalLoanTerms):
    kind: Literal["loan", "overdraft"] = "loan"
    currency: Currency | None = None
    amount: Money | None = None
    tracking_mode: TrackingMode = "new"
    linked_account_id: UUID | None = None
    linked_sub_ledger_id: UUID | None = None

    @model_validator(mode="after")
    def check_terms(self):
        if self.kind == "overdraft" and self.total_to_repay is not None:
            raise ValueError("A fixed total to repay applies only to a loan.")
        if self.amount is None and (self.tracking_mode == "new" or self.kind == "overdraft"):
            raise ValueError("Enter the original amount borrowed or overdraft limit.")
        if self.tracking_mode == "existing":
            if self.opening_balance is None or self.opening_balance_date is None:
                raise ValueError("Enter the opening balance and its date for an existing loan.")
            if self.kind == "loan" and self.opening_balance == 0:
                raise ValueError("The opening balance for an existing loan must be greater than zero.")
        elif self.opening_balance is not None or self.opening_balance_date is not None:
            raise ValueError("Opening balances are for loans already underway.")
        if self.next_payment_on and self.repayment_frequency is None:
            raise ValueError("Choose a repayment frequency for the next payment date.")
        if self.payments_remaining is not None and (
            self.next_payment_on is None or self.repayment_frequency in (None, "once")
        ):
            raise ValueError("Payments remaining needs a recurring frequency and next payment date.")
        if self.next_payment_on:
            try:
                final = final_scheduled_payment_date(self.repayment_frequency, self.next_payment_on, self.payments_remaining)
            except (OverflowError, ValueError) as exc:
                raise ValueError("The final scheduled payment exceeds the supported date range.") from exc
            if self.ends_on and (final or self.next_payment_on) > self.ends_on:
                raise ValueError("The payment schedule must end on or before the end date.")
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


class UpdateLoanRequest(OptionalLoanTerms):
    tracking_mode: TrackingMode | None = None
    amount: Money | None = None
    status: LoanStatus | None = None


class CreatedLoan(CreateLoanRequest):
    id: UUID
    currency: Currency
    status: LoanStatus
    ledger_account_id: UUID | None

    @computed_field
    @property
    def final_scheduled_payment_date(self) -> date | None:
        if self.repayment_frequency == "once" and not self.next_payment_on:
            return self.repayment_date
        return final_scheduled_payment_date(self.repayment_frequency, self.next_payment_on, self.payments_remaining)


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
    except LoanSectionAlreadyTracked:
        raise HTTPException(status_code=409, detail="You already track a loan from this statement section.") from None
    except FulizaAccountMismatch:
        raise HTTPException(status_code=422, detail="Choose an M-Pesa account for Fuliza.") from None
    except FulizaAlreadyTracked:
        raise HTTPException(status_code=409, detail="You already track Fuliza on this account.") from None
    except LoanSourceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CurrencyMismatch as exc:
        raise HTTPException(status_code=422, detail="Use the linked account's currency.") from exc
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error creating loan for user %s", user_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None


@router.get("/loans/{loan_id}", response_model=CreatedLoan)
async def get_loan_terms_endpoint(
    loan_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
):
    """Read the loan’s stored terms for editing."""
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE)
    try:
        loan = await get_loan_terms(pool, loan_id=loan_id, user_id=user_id)
    except Exception:
        logger.exception("Unexpected error loading loan %s for user %s", loan_id, user_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None
    if loan is None:
        raise HTTPException(status_code=404, detail="Loan not found.")
    return loan


@router.patch("/loans/{loan_id}", response_model=CreatedLoan)
async def update_loan_endpoint(
    loan_id: UUID,
    payload: UpdateLoanRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
):
    """Update selected terms or mark a loan paid off or closed.

    Omitted fields keep their values. Send null to clear an optional field,
    including the previous lender or repayment day when switching types.
    """
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Choose at least one loan field to update.")
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE)
    try:
        async with pool.acquire() as conn, conn.transaction():
            current = await get_loan_terms(conn, loan_id=loan_id, user_id=user_id, lock=True)
            if current is None:
                raise HTTPException(status_code=404, detail="Loan not found.")
            # Validate against the locked version so concurrent edits to different fields compose.
            try:
                updated = CreatedLoan.model_validate({**current, **changes})
            except ValidationError as exc:
                error = exc.errors()[0]
                field = ".".join(map(str, error["loc"]))
                detail = error["msg"].removeprefix("Value error, ")
                raise HTTPException(422, detail=f"{field}: {detail}" if field else detail) from None
            changes = {field: value for field, value in changes.items() if value != current[field]}
            if changes:
                await save_loan_terms(conn, loan_id=loan_id, user_id=user_id, current=current, changes=changes)
            return updated
    except FulizaAccountMismatch:
        raise HTTPException(status_code=422, detail="Choose an M-Pesa account for Fuliza.") from None
    except FulizaAlreadyTracked:
        raise HTTPException(status_code=409, detail="You already track Fuliza on this account.") from None
    except LoanSourceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error updating loan %s for user %s", loan_id, user_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None
