import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import asyncpg

from app.services.phone_contacts import SMSConsentRequired
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import get_current_user_id
from app.repositories.money_plans import (
    InvalidCopySelectionError,
    add_money_plan_entries,
    add_money_plan_entry,
    create_money_plan,
    delete_money_plan,
    delete_money_plan_entry,
    duplicate_money_plan,
    get_money_plan,
    list_money_plans,
    start_money_plan,
    update_money_plan,
    update_money_plan_entry,
)

from app.services.money_plan_status import PlanStatus

logger = logging.getLogger(__name__)

router = APIRouter(tags=["money-plans"])

Period = Literal["daily", "weekly", "monthly", "annual", "custom"]


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip() or None


PlanName = Annotated[str | None, AfterValidator(_clean_optional_text)]
CurrencyCode = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{3}$")]


class CreateMoneyPlanRequest(BaseModel):
    # The plan's optional alias, e.g. "November salary".
    name: PlanName = None
    period: Period
    starts_at: datetime
    ends_at: datetime
    repeat_after_end: bool = False

    @model_validator(mode="after")
    def check_window(self) -> "CreateMoneyPlanRequest":
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        return self


def _valid_time_zone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Choose a valid time zone") from None
    return value


AlertChannel = Literal["app", "sms", "email"]
AlertLevel = Annotated[str, StringConstraints(pattern=r"^(?:[5-9][0-9]|100|101)$")]


class CopyPlanAlerts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category_ids: list[UUID]
    levels: dict[AlertChannel, list[AlertLevel]]


class DuplicateMoneyPlanRequest(CreateMoneyPlanRequest):
    model_config = ConfigDict(extra="forbid")
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    time_zone: Annotated[str, AfterValidator(_valid_time_zone)] = "Africa/Nairobi"
    request_id: UUID | None = None
    entry_ids: list[UUID] | None = None
    alerts: CopyPlanAlerts | None = None


AlertMessage = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class UpdateMoneyPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: PlanName = None
    period: Period | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    currency: CurrencyCode | None = None
    repeat_after_end: bool | None = None

    alert_category_ids: list[UUID] | None = None
    alert_templates: dict[AlertChannel, Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]] | None = None
    alert_level_templates: dict[AlertChannel, dict[AlertLevel, AlertMessage]] | None = None
    alert_threshold: int | None = Field(default=None, ge=50, le=99)

    @model_validator(mode="after")
    def check_changes(self) -> "UpdateMoneyPlanRequest":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        for name in self.model_fields_set - {"name", "alert_threshold"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class MoneyPlanResponse(BaseModel):
    id: UUID
    name: str | None
    period: str
    starts_at: datetime
    ends_at: datetime
    currency: str
    status: PlanStatus
    started_at: datetime | None = None
    status_since: datetime
    created_at: datetime
    updated_at: datetime
    repeat_after_end: bool = False
    repeat_generated_at: datetime | None = None


class MoneyPlanSummary(BaseModel):
    income: Decimal
    spending: Decimal
    loan_repayments: Decimal
    savings: Decimal
    left_over: Decimal
    will_save: Decimal
    save_rate: Decimal | None


class MoneyPlanListItem(MoneyPlanResponse):
    entry_count: int
    summary: MoneyPlanSummary


def _entry_label(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("Enter a label for this plan entry")
    return value


EntryKind = Literal["income", "expense"]
EntryType = Literal["general", "saving", "loan_repayment"]
EntryLabel = Annotated[str, AfterValidator(_entry_label)]
EntryAmount = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)]


class EntryDetails(BaseModel):
    institution_id: UUID | None = None
    institution_other: Annotated[str | None, AfterValidator(_clean_optional_text)] = None
    product_name: Annotated[str | None, AfterValidator(_clean_optional_text)] = None
    account_id: UUID | None = None
    loan_id: UUID | None = None
    loan_outstanding: EntryAmount | None = None
    loan_end_date: date | None = None


class CreateMoneyPlanEntryRequest(EntryDetails):
    kind: EntryKind
    entry_type: EntryType = "general"
    label: EntryLabel
    amount: EntryAmount | None = None
    category_id: UUID | None = None
    expected_date: date | None = None
    note: str | None = None

    @model_validator(mode="after")
    def check_entry_type(self) -> "CreateMoneyPlanEntryRequest":
        if self.amount is None and ("amount" in self.model_fields_set or self.loan_id is None):
            raise ValueError("Enter the planned amount")
        if self.kind == "income" and self.entry_type != "general":
            raise ValueError("Income entries must have entry_type general")
        return self


class UpdateMoneyPlanEntryRequest(EntryDetails):
    model_config = ConfigDict(extra="forbid")
    kind: EntryKind | None = None
    entry_type: EntryType | None = None
    label: EntryLabel | None = None
    amount: EntryAmount | None = None
    category_id: UUID | None = None
    expected_date: date | None = None
    note: str | None = None

    @model_validator(mode="after")
    def check_changes(self) -> "UpdateMoneyPlanEntryRequest":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        for name in self.model_fields_set & {"kind", "entry_type", "label", "amount"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class MoneyPlanEntryResponse(EntryDetails):
    id: UUID
    plan_id: UUID
    kind: str
    entry_type: str
    label: str
    amount: Decimal
    category_id: UUID | None
    expected_date: date | None
    note: str | None
    sort_order: int
    created_at: datetime
    updated_at: datetime


class MoneyPlanEntryDetail(MoneyPlanEntryResponse):
    institution_name: str | None = None
    account_name: str | None = None
    loan_lender_name: str | None = None
    loan_kind: Literal["loan", "overdraft"] | None = None


class MoneyPlanActual(BaseModel):
    income: Decimal
    spending: Decimal
    loan_repayments: Decimal
    savings: Decimal


class MoneyPlanUnallocated(BaseModel):
    count: int
    amount: Decimal


class MoneyPlanDetailResponse(MoneyPlanListItem):
    entries: list[MoneyPlanEntryDetail]
    actual: MoneyPlanActual | None = None
    entry_actuals: dict[UUID, Decimal] | None = None
    unallocated: MoneyPlanUnallocated | None = None
    alert_category_ids: list[UUID] = Field(default_factory=list)
    alert_level_templates: dict[str, dict[str, str]] = Field(default_factory=dict)


class MoneyPlanListResponse(BaseModel):
    items: list[MoneyPlanListItem]


def _check_plan_window_conflict(error: Exception) -> None:
    if isinstance(error, asyncpg.UniqueViolationError) and error.constraint_name == "money_plans_unique_window_idx":
        raise HTTPException(409, "You already have a plan for these dates. Choose a different date range.") from None


def _require_pool(pool: asyncpg.Pool | None) -> None:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)


@router.post("/money-plans", response_model=MoneyPlanResponse, status_code=status.HTTP_201_CREATED)
async def create_money_plan_endpoint(
    payload: CreateMoneyPlanRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    _require_pool(pool)

    try:
        plan = await create_money_plan(
            pool,
            user_id=user_id,
            name=payload.name,
            period=payload.period,
            starts_at=payload.starts_at,
            ends_at=payload.ends_at,
            repeat_after_end=payload.repeat_after_end,
        )
    except Exception as error:
        _check_plan_window_conflict(error)
        logger.error("Unexpected error creating money plan for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None

    return plan


@router.post("/money-plans/{plan_id}/duplicate", response_model=MoneyPlanListItem, status_code=status.HTTP_201_CREATED)
async def duplicate_money_plan_endpoint(
    plan_id: UUID,
    payload: DuplicateMoneyPlanRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    _require_pool(pool)
    try:
        plan = await duplicate_money_plan(
            pool, user_id=user_id, plan_id=plan_id, inherit_name="name" not in payload.model_fields_set,
            **payload.model_dump(),
        )
    except SMSConsentRequired as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except InvalidCopySelectionError:
        raise HTTPException(
            status_code=409, detail="Some selected entries or alerts have changed. Reopen the copy drawer and try again.",
        ) from None
    except Exception as error:
        _check_plan_window_conflict(error)
        logger.exception("Unexpected error duplicating money plan %s for user %s", plan_id, user_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None
    if plan is None:
        raise HTTPException(status_code=404, detail="Money plan not found")
    return plan


@router.get("/money-plans", response_model=MoneyPlanListResponse)
async def list_money_plans_endpoint(
    status_filter: PlanStatus | None = Query(default=None, alias="status"),
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    _require_pool(pool)

    try:
        plans = await list_money_plans(pool, user_id=user_id, status=status_filter)
    except Exception:
        logger.error("Unexpected error listing money plans for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None

    return {"items": plans}


@router.patch("/money-plans/{plan_id}", response_model=MoneyPlanResponse)
async def update_money_plan_endpoint(
    plan_id: UUID,
    payload: Annotated[UpdateMoneyPlanRequest, Body(examples=[{"name": "January plan"}])],
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    _require_pool(pool)
    try:
        plan = await update_money_plan(
            pool, user_id=user_id, plan_id=plan_id, changes=payload.model_dump(exclude_unset=True),
        )
    except SMSConsentRequired as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except Exception as error:
        _check_plan_window_conflict(error)
        logger.exception("Unexpected error updating money plan %s", plan_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None
    if plan == "not_found":
        raise HTTPException(status_code=404, detail="Money plan not found")
    if plan == "not_draft":
        raise HTTPException(status_code=409, detail="Archived plans cannot be updated")
    if plan == "loan_currency_conflict":
        raise HTTPException(status_code=409, detail="Unlink loans in other currencies before changing the plan currency")
    if plan == "invalid_window":
        raise HTTPException(status_code=422, detail="ends_at must be after starts_at")
    return plan


@router.post("/money-plans/{plan_id}/start", response_model=MoneyPlanResponse)
async def start_money_plan_endpoint(
    plan_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    _require_pool(pool)
    try:
        plan = await start_money_plan(pool, user_id=user_id, plan_id=plan_id)
    except Exception:
        logger.exception("Unexpected error starting money plan %s for user %s", plan_id, user_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None
    if plan == "not_found":
        raise HTTPException(status_code=404, detail="Money plan not found")
    if plan == "not_draft":
        raise HTTPException(status_code=409, detail="Only draft plans can start early")
    return plan


@router.delete("/money-plans/{plan_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_money_plan_endpoint(
    plan_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> None:
    _require_pool(pool)

    try:
        deleted = await delete_money_plan(pool, user_id=user_id, plan_id=plan_id)
    except Exception:
        logger.error("Unexpected error deleting money plan %s", plan_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None

    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Money plan not found")


@router.get("/money-plans/{plan_id}", response_model=MoneyPlanDetailResponse)
async def get_money_plan_endpoint(
    plan_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    _require_pool(pool)
    try:
        plan = await get_money_plan(pool, user_id=user_id, plan_id=plan_id)
    except Exception:
        logger.error("Unexpected error reading money plan %s", plan_id, exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE) from None
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Money plan not found")
    return plan


@router.post("/money-plans/{plan_id}/entries", response_model=MoneyPlanEntryResponse, status_code=status.HTTP_201_CREATED)
async def add_money_plan_entry_endpoint(
    plan_id: UUID,
    payload: Annotated[CreateMoneyPlanEntryRequest, Body(examples=[{"kind": "expense", "label": "Transport", "amount": "500.00"}])],
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    _require_pool(pool)
    try:
        entry = await add_money_plan_entry(pool, user_id=user_id, plan_id=plan_id, **payload.model_dump(exclude_unset=True))
    except Exception:
        logger.exception("Unexpected error adding an entry to money plan %s", plan_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None

    if entry == "not_found":
        raise HTTPException(status_code=404, detail="Money plan not found")
    if entry == "not_draft":
        raise HTTPException(status_code=409, detail="Only draft plans can have entries added")
    _check_entry_fields(entry)
    return entry



@router.post(
    "/money-plans/{plan_id}/entries/batch",
    response_model=list[MoneyPlanEntryResponse],
    status_code=status.HTTP_201_CREATED,
)
async def add_money_plan_entries_endpoint(
    plan_id: UUID,
    payload: Annotated[list[CreateMoneyPlanEntryRequest], Body(min_length=1)],
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> list[dict]:
    _require_pool(pool)
    try:
        entries = await add_money_plan_entries(
            pool, user_id=user_id, plan_id=plan_id,
            entries=[entry.model_dump(exclude_unset=True) for entry in payload],
        )
    except Exception:
        logger.exception("Unexpected error adding entries to money plan %s", plan_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None
    if isinstance(entries, str):
        _check_entry_target(entries)
        _check_entry_fields(entries)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE)
    return entries


_ENTRY_URL = "/money-plans/{plan_id}/entries/{entry_id}"


_ENTRY_ERRORS = {
    "invalid_category": "Choose one of your categories matching the entry's kind",
    "invalid_entry_type": "Income entries must have entry_type general",
    "invalid_details": "These details do not apply to this entry type",
    "conflicting_institution": "Choose a listed institution or enter an unlisted name",
    "invalid_institution": "Choose an active institution for this entry type",
    "conflicting_lender": "Choose a tracked loan or enter a lender",
    "invalid_loan": "Choose an active loan or overdraft in the plan currency",
    "missing_amount": "Enter the planned repayment amount",
    "invalid_account": "Choose one of your active accounts",
}


def _check_entry_fields(outcome: dict | str) -> None:
    if isinstance(outcome, str) and outcome in _ENTRY_ERRORS:
        raise HTTPException(status_code=422, detail=_ENTRY_ERRORS[outcome])


def _check_entry_target(outcome: dict | str) -> None:
    if outcome == "not_found":
        raise HTTPException(status_code=404, detail="Money plan entry not found")
    if outcome == "not_draft":
        raise HTTPException(status_code=409, detail="Only draft plan entries can be changed")


@router.patch(_ENTRY_URL, response_model=MoneyPlanEntryResponse)
async def update_money_plan_entry_endpoint(
    plan_id: UUID,
    entry_id: UUID,
    payload: Annotated[UpdateMoneyPlanEntryRequest, Body(examples=[{"amount": "750.00"}])],
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    _require_pool(pool)
    try:
        entry = await update_money_plan_entry(
            pool, user_id=user_id, plan_id=plan_id, entry_id=entry_id, changes=payload.model_dump(exclude_unset=True)
        )
    except Exception:
        logger.exception("Unexpected error updating entry %s in money plan %s", entry_id, plan_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None
    _check_entry_target(entry)
    _check_entry_fields(entry)
    return entry


@router.delete(_ENTRY_URL, status_code=status.HTTP_204_NO_CONTENT)
async def delete_money_plan_entry_endpoint(
    plan_id: UUID,
    entry_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> None:
    _require_pool(pool)
    try:
        outcome = await delete_money_plan_entry(pool, user_id=user_id, plan_id=plan_id, entry_id=entry_id)
    except Exception:
        logger.exception("Unexpected error deleting entry %s in money plan %s", entry_id, plan_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None
    _check_entry_target(outcome)
