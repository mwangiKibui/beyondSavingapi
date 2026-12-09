"""Admin management of pricing plans and their limits."""

import logging
from typing import Annotated, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, StrictInt, StringConstraints

from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import require_admin
from app.repositories.plans import (
    create_pricing_plan,
    list_plans_with_limits,
    lock_pricing_plan,
    plan_exists,
    save_pricing_plan,
    update_plan_limit,
)
from app.services.limits import LIMIT_KEYS
from app.services.pricing_features import PRICING_FEATURES, PRICING_FEATURE_BY_KEY

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])

# FastAPI answers 422 for any other key (the known set lives in limits.py).
LimitKey = Literal[LIMIT_KEYS]  # type: ignore[valid-type]


class PlanLimit(BaseModel):
    limit_key: str
    value: int | None


PlanStatus = Literal["draft", "published", "archived"]
PricingModel = Literal["subscription", "per_feature", "usage_based"]
PlanName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
MessageAllowance = Annotated[StrictInt, Field(ge=0, le=2_147_483_647)]
Price = Annotated[StrictInt, Field(gt=0, le=2_147_483_647)]


class PricingPlanRequest(BaseModel):
    name: PlanName
    status: PlanStatus
    pricing_model: PricingModel = "subscription"
    monthly_price_minor: Price | None
    yearly_price_minor: Price | None
    monthly_sms: MessageAllowance
    monthly_email: MessageAllowance
    pricing_items: list["PricingItemRequest"] = Field(default_factory=list, max_length=50)


class PricingItemRequest(BaseModel):
    key: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$", max_length=60)]
    name: PlanName | None = None
    monthly_price_minor: Price | None = None
    yearly_price_minor: Price | None = None
    unit_label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)] | None = None
    unit_price_minor: Price | None = None


class PricingItemResponse(BaseModel):
    key: str
    name: str
    monthly_price_minor: int | None
    yearly_price_minor: int | None
    unit_label: str | None
    unit_price_minor: int | None


class PricingFeatureResponse(BaseModel):
    key: str
    label: str


class CreatePricingPlanRequest(PricingPlanRequest):
    key: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$", max_length=60)]


class PlanResponse(BaseModel):
    id: UUID
    key: str
    name: str
    limits: list[PlanLimit]
    status: PlanStatus = "draft"
    pricing_model: PricingModel = "subscription"
    monthly_price_minor: int | None = None
    yearly_price_minor: int | None = None
    monthly_sms: int = 0
    monthly_email: int = 0
    pricing_items: list[PricingItemResponse] = Field(default_factory=list)


class UpdateLimitRequest(BaseModel):
    # Required, but may be null (unlimited); never negative.
    value: Annotated[StrictInt | None, Field(ge=0)]


def _server_error(action: str, admin_id: UUID) -> HTTPException:
    logger.error("Unexpected error %s, admin %s", action, admin_id, exc_info=True)
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE)


@router.get("/plans", response_model=list[PlanResponse])
async def list_plans_endpoint(
    admin_id: UUID = Depends(require_admin),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> list[dict]:
    try:
        return await list_plans_with_limits(pool)
    except Exception:
        raise _server_error("listing plans", admin_id) from None


def _validate_pricing(key: str, pricing: PricingPlanRequest) -> None:
    if len({item.key for item in pricing.pricing_items}) != len(pricing.pricing_items):
        raise HTTPException(422, "Pricing item keys must be unique")
    if pricing.pricing_model == "subscription":
        if pricing.pricing_items:
            raise HTTPException(422, "Subscription plans use the plan's monthly or yearly price")
        has_price = pricing.monthly_price_minor is not None or pricing.yearly_price_minor is not None
    elif pricing.pricing_model == "per_feature":
        if any(item.key not in PRICING_FEATURE_BY_KEY for item in pricing.pricing_items):
            raise HTTPException(422, "Choose a feature from the available feature list")
        if pricing.monthly_price_minor is not None or pricing.yearly_price_minor is not None:
            raise HTTPException(422, "Per-feature plans set prices on each feature")
        if any(item.unit_label is not None or item.unit_price_minor is not None for item in pricing.pricing_items):
            raise HTTPException(422, "Per-feature items cannot have a usage unit rate")
        if any(item.monthly_price_minor is None and item.yearly_price_minor is None for item in pricing.pricing_items):
            raise HTTPException(422, "Set a monthly or yearly price for each feature")
        has_price = bool(pricing.pricing_items)
    else:
        if pricing.monthly_price_minor is not None or pricing.yearly_price_minor is not None:
            raise HTTPException(422, "Usage-based plans set a rate for each usage item")
        if any(item.monthly_price_minor is not None or item.yearly_price_minor is not None for item in pricing.pricing_items):
            raise HTTPException(422, "Usage-based items use a per-unit rate")
        if any(item.name is None or item.unit_label is None or item.unit_price_minor is None for item in pricing.pricing_items):
            raise HTTPException(422, "Enter a name, unit, and price for each usage item")
        has_price = bool(pricing.pricing_items)
    if key == "free":
        if has_price or pricing.status != "published" or pricing.pricing_model != "subscription":
            raise HTTPException(422, "The default Free plan must stay published and free")
    elif pricing.status == "published" and not has_price:
        raise HTTPException(422, "Set a monthly or yearly price before publishing")


def _pricing_dump(pricing: PricingPlanRequest, *, exclude: set[str] | None = None) -> dict:
    data = pricing.model_dump(exclude=exclude)
    if pricing.pricing_model == "per_feature":
        for item in data["pricing_items"]:
            item["name"] = PRICING_FEATURE_BY_KEY[item["key"]]["label"]
    return data


@router.get("/pricing-features", response_model=list[PricingFeatureResponse])
async def list_pricing_features_endpoint(
    _admin_id: UUID = Depends(require_admin),
) -> list[dict[str, str]]:
    return list(PRICING_FEATURES)


@router.post("/plans", response_model=PlanResponse, status_code=status.HTTP_201_CREATED)
async def create_pricing_plan_endpoint(
    body: CreatePricingPlanRequest,
    admin_id: UUID = Depends(require_admin),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    if body.key == "free":
        raise HTTPException(409, "That plan key is already in use")
    _validate_pricing(body.key, body)
    try:
        async with pool.acquire() as conn, conn.transaction():
            plan_id = await create_pricing_plan(conn, key=body.key, name=body.name, limit_keys=LIMIT_KEYS)
            return await save_pricing_plan(conn, plan_id=plan_id, **_pricing_dump(body, exclude={"key"}))
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, "That plan key is already in use") from None
    except Exception:
        raise _server_error("creating a pricing plan", admin_id) from None


@router.put("/plans/{plan_id}", response_model=PlanResponse)
async def update_pricing_plan_endpoint(
    plan_id: UUID,
    body: PricingPlanRequest,
    admin_id: UUID = Depends(require_admin),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    try:
        async with pool.acquire() as conn, conn.transaction():
            key = await lock_pricing_plan(conn, plan_id=plan_id)
            if key is None:
                raise HTTPException(404, "Plan not found")
            _validate_pricing(key, body)
            return await save_pricing_plan(conn, plan_id=plan_id, **_pricing_dump(body))
    except HTTPException:
        raise
    except Exception:
        raise _server_error(f"updating pricing plan {plan_id}", admin_id) from None


@router.patch("/plans/{plan_id}/limits/{limit_key}", response_model=PlanLimit)
async def update_plan_limit_endpoint(
    plan_id: UUID,
    limit_key: LimitKey,
    body: UpdateLimitRequest,
    admin_id: UUID = Depends(require_admin),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    try:
        updated = await update_plan_limit(pool, plan_id=plan_id, limit_key=limit_key, value=body.value)
        if updated is None:
            found = await plan_exists(pool, plan_id=plan_id)
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="This plan has no such limit" if found else "Plan not found",
            )
    except HTTPException:
        raise
    except Exception:
        raise _server_error(f"updating limit {limit_key} of plan {plan_id}", admin_id) from None
    logger.info("Admin %s set %s on plan %s to %s", admin_id, limit_key, plan_id, body.value)
    return updated
