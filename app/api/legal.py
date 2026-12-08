import logging
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE, LegalConsentConflict
from app.core.request_metadata import request_metadata
from app.core.security import AuthContext, get_auth_context
from app.repositories.legal import (
    ConsentUserMissing,
    LegalDocumentsChanged,
    LegalDocumentsUnavailable,
    current_documents,
    record_consent,
)

router = APIRouter(tags=["legal"])
logger = logging.getLogger(__name__)


class LegalDocument(BaseModel):
    id: UUID
    kind: Literal["terms", "privacy"]
    version: str
    url: str


class ConsentRequest(BaseModel):
    document_ids: list[UUID] = Field(min_length=2, max_length=2)


@router.get("/legal/current", response_model=list[LegalDocument])
async def get_current_documents(response: Response, pool: asyncpg.Pool | None = Depends(get_pool)) -> list[dict]:
    if pool is None:
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE)
    try:
        documents = await current_documents(pool)
    except Exception as exc:
        logger.exception("Could not load current legal documents")
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc
    response.headers["Cache-Control"] = "no-store"
    return documents


@router.post("/me/consents", status_code=204)
async def accept_current_documents(
    payload: ConsentRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> None:
    if ctx.impersonated_by is not None:
        raise HTTPException(status_code=403, detail="Exit impersonation before accepting legal documents")
    if pool is None:
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE)

    ip, user_agent = request_metadata(request)
    try:
        async with pool.acquire() as conn, conn.transaction():
            await record_consent(
                conn, user_id=ctx.user_id, method="prompt", document_ids=payload.document_ids,
                ip=ip, user_agent=user_agent,
            )
    except LegalDocumentsChanged as exc:
        raise LegalConsentConflict() from exc
    except ConsentUserMissing as exc:
        raise HTTPException(status_code=401, detail="Invalid or missing session") from exc
    except LegalDocumentsUnavailable as exc:
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc
    except Exception as exc:
        logger.exception("Could not record consent for user %s", ctx.user_id)
        raise HTTPException(status_code=503, detail=GENERIC_ERROR_MESSAGE) from exc
