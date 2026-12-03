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


class LoanListResponse(BaseModel):
    items: list[LoanListItem]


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
