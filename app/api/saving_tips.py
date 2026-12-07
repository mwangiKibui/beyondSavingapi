import logging
from datetime import date
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import get_current_user_id
from app.repositories.saving_tips import list_active_tips

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/saving-tips", tags=["saving tips"])


TipSourceType = Literal["article", "video", "regulator", "advisor"]


class SavingTip(BaseModel):
    id: UUID
    title: str
    body: str
    contributor: str
    source_type: TipSourceType
    source_url: str
    reviewed_at: date


class SavingTipTheme(BaseModel):
    theme: str
    tips: list[SavingTip]


class SavingTipsResponse(BaseModel):
    themes: list[SavingTipTheme]


@router.get("", response_model=SavingTipsResponse)
async def list_saving_tips(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    if pool is None:
        logger.error("Database pool unavailable while listing saving tips")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)
    try:
        return {"themes": await list_active_tips(pool)}
    except Exception:
        logger.exception("Unexpected error listing saving tips for user %s", user_id)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE) from None
