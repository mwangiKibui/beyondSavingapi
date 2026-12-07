import logging
from contextlib import contextmanager
from datetime import date
from typing import Annotated
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, HttpUrl, StrictBool, model_validator

from app.api.saving_tips import SavingTip, TipSourceType
from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import require_admin
from app.repositories.saving_tips import create_tip, list_all_tips, update_tip

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin/saving-tips", tags=["admin"])


def _nonblank(value: str) -> str:
    value = value.strip()
    if not value or "\x00" in value:
        raise ValueError("Enter a nonblank value without null characters")
    return value


def _source_url(value: str) -> str:
    value = value.strip()
    if not value.isprintable() or any(c.isspace() or c == "\\" for c in value):
        raise ValueError("Enter an absolute HTTP or HTTPS source URL")
    # HttpUrl validates the host and port but also accepts URL shorthand.
    # Check the authority in the original string so a missing host is rejected.
    if not value.lower().startswith(("http://", "https://")) or value.split("://", 1)[1].startswith("/"):
        raise ValueError("Enter an absolute HTTP or HTTPS source URL")
    url = HttpUrl(value)
    if not url.host or url.username or url.password:
        raise ValueError("Enter a source URL with a host and without sign-in details")
    return str(url)


def _iso_date(value: object) -> object:
    if not isinstance(value, str) or len(value) != 10 or value[4] != "-" or value[7] != "-":
        raise ValueError("Enter a review date as YYYY-MM-DD")
    return value


TipText = Annotated[str, AfterValidator(_nonblank)]
SourceUrl = Annotated[str, AfterValidator(_source_url)]
ReviewDate = Annotated[date, BeforeValidator(_iso_date)]


class TipCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: TipText
    body: TipText
    theme: TipText
    contributor: TipText
    source_type: TipSourceType
    source_url: SourceUrl
    reviewed_at: ReviewDate


class TipPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: TipText | None = None
    body: TipText | None = None
    theme: TipText | None = None
    contributor: TipText | None = None
    source_type: TipSourceType | None = None
    source_url: SourceUrl | None = None
    reviewed_at: ReviewDate | None = None
    is_active: StrictBool | None = None

    @model_validator(mode="after")
    def validate_changes(self):
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Provide at least one change and a value for each field")
        return self


class AdminSavingTip(SavingTip):
    theme: str
    is_active: bool


class AdminSavingTips(BaseModel):
    items: list[AdminSavingTip]


@contextmanager
def _database_errors(action: str, admin_id: UUID):
    try:
        yield
    except Exception:
        logger.exception("Error %s saving tips for admin %s", action, admin_id)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, GENERIC_ERROR_MESSAGE) from None


def _require_tip(row):
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Saving tip not found")
    return row


@router.get("", response_model=AdminSavingTips)
async def list_tips(admin_id: UUID = Depends(require_admin), pool: asyncpg.Pool = Depends(get_pool)):
    with _database_errors("listing", admin_id):
        return {"items": await list_all_tips(pool)}


@router.post("", response_model=AdminSavingTip, status_code=status.HTTP_201_CREATED)
async def add_tip(body: TipCreate, admin_id: UUID = Depends(require_admin), pool: asyncpg.Pool = Depends(get_pool)):
    with _database_errors("creating", admin_id):
        return await create_tip(pool, **body.model_dump())


@router.patch("/{tip_id}", response_model=AdminSavingTip)
async def edit_tip(tip_id: UUID, body: TipPatch, admin_id: UUID = Depends(require_admin),
                   pool: asyncpg.Pool = Depends(get_pool)):
    with _database_errors("updating", admin_id):
        row = await update_tip(pool, tip_id, body.model_dump(exclude_unset=True))
    return _require_tip(row)


@router.delete("/{tip_id}", status_code=status.HTTP_204_NO_CONTENT)
async def retire_tip(tip_id: UUID, admin_id: UUID = Depends(require_admin), pool: asyncpg.Pool = Depends(get_pool)):
    with _database_errors("retiring", admin_id):
        row = await update_tip(pool, tip_id, {"is_active": False})
    _require_tip(row)
