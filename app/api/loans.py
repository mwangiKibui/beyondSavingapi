import logging
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from app.api.loan_creation import Frequency, TrackingMode
from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import get_current_user_id
from app.repositories.loan_activity import get_loan_activity
from app.repositories.loans import list_loans

logger = logging.getLogger(__name__)
router = APIRouter(tags=["loans"])
LoanKind = Literal["loan", "overdraft"]
LoanStatus = Literal["active", "paid_off", "closed"]


class LoanListItem(BaseModel):
    id: UUID
    kind: LoanKind
    status: LoanStatus
    name: str | None
    lender_name: str
    currency: str
    amount: Decimal | None
    total_to_repay: Decimal | None
    tracking_mode: TrackingMode
    opening_balance: Decimal | None
    opening_balance_date: date | None
    next_payment_on: date | None
    repayment_frequency: Frequency | None
    instalment: Decimal | None
    payments_remaining: int | None
    final_scheduled_payment_date: date | None
    balance: Decimal
    percent_paid_off: Decimal | None
    next_repayment_date: date | None


class OverdraftListItem(LoanListItem):
    kind: Literal["overdraft"]
    linked_account_name: str | None = None
    drawn_month: Decimal = Decimal("0.00")
    repaid_month: Decimal = Decimal("0.00")
    charges_month: Decimal = Decimal("0.00")
    drawn_year: Decimal = Decimal("0.00")
    repaid_year: Decimal = Decimal("0.00")
    charges_year: Decimal = Decimal("0.00")


class LoanListResponse(BaseModel):
    items: list[OverdraftListItem | LoanListItem]


@router.get("/loans", response_model=LoanListResponse)
async def list_loans_endpoint(
    kind: LoanKind | None = None,
    status_filter: LoanStatus | None = Query(default=None, alias="status"),
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)
    try:
        items = await list_loans(pool, user_id=user_id, kind=kind, status=status_filter)
    except Exception:
        logger.exception("Could not list loans for user %s", user_id)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE) from None
    return {"items": items}


class LoanActivityItem(BaseModel):
    transaction_id: UUID
    txn_date: date
    description: str | None
    direction: Literal["in", "out"]
    kind: Literal["repayment", "overdraft_repayment", "payout", "charge", "statement"]
    amount: Decimal
    currency: str
    principal: Decimal | None = None
    interest: Decimal | None = None
    balance_owed: Decimal | None = None


class LoanActivityResponse(BaseModel):
    items: list[LoanActivityItem]
    total: int
    interest_paid: Decimal | None
    projected_end_date: date | None


@router.get("/loans/{loan_id}/activity", response_model=LoanActivityResponse)
async def loan_activity_endpoint(
    loan_id: UUID,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=2_147_483_647),
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """Recent recorded activity and identifiable interest paid, in the loan's currency."""
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)
    try:
        async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            result = await get_loan_activity(conn, user_id=user_id, loan_id=loan_id, limit=limit, offset=offset)
    except Exception:
        logger.exception("Could not load loan activity for loan %s, user %s", loan_id, user_id)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE) from None
    if result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Loan not found.")
    return result
