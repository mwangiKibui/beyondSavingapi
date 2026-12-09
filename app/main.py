import logging
from contextlib import asynccontextmanager

import asyncpg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from app.api import (
    accounts,
    loan_creation,
    admin,
    admin_keywords,
    admin_institutions,
    admin_merchants,
    admin_plans,
    admin_saving_tips,
    admin_statement_layouts,
    auth,
    google_auth,
    google_account,
    legal,
    budget_plans,
    categories,
    category_applies,
    dashboard,
    institutions,
    money_plans,
    notifications,
    phone,
    reports,
    loans,
    saving_tips,
    search,
    statement_imports,
    statement_layouts,
    sub_ledgers,
    transactions,
    transfer_reasons,
    uncategorised,
    users,
)
from app.core.config import get_settings
from app.core.errors import LegalConsentConflict
from app.core.log_redaction import install_search_redaction
from app.core.redis import get_redis
from app.core.security import EmailVerificationRequired
from app.core.storage import ensure_bucket, get_storage_client
from app.services.statement_profiles import ensure_builtin_profiles

# Root logger defaults to WARNING, which would silently swallow the app's
# own logger.info() calls (e.g. the password-reset dev-mode log) even
# though uvicorn's request logs still show up.
logging.basicConfig(level=logging.INFO)
# Search text never reaches the request log (ab-307).
install_search_redaction()

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    try:
        ensure_bucket(settings.storage_bucket)
    except Exception:
        logger.warning("Could not reach object storage at startup; continuing in a degraded state.", exc_info=True)

    try:
        app.state.db_pool = await asyncpg.create_pool(settings.database_url, timeout=5)
    except Exception:
        logger.warning("Could not reach Postgres at startup; continuing in a degraded state.", exc_info=True)
        app.state.db_pool = None

    if app.state.db_pool is not None and settings.seed_builtin_profiles:
        await ensure_builtin_profiles(app.state.db_pool)

    yield

    if app.state.db_pool is not None:
        await app.state.db_pool.close()


app = FastAPI(title="beyondSaving API", lifespan=lifespan)


@app.exception_handler(EmailVerificationRequired)
async def email_verification_required(_request: Request, error: EmailVerificationRequired) -> JSONResponse:
    return JSONResponse(status_code=error.status_code, content={"code": "email_unverified", "detail": error.detail})



@app.exception_handler(LegalConsentConflict)
async def legal_consent_conflict(_request: Request, error: LegalConsentConflict) -> JSONResponse:
    return JSONResponse(status_code=error.status_code, content={"code": "legal_documents_changed", "detail": error.detail})


_cors_origins = [origin.strip() for origin in get_settings().cors_origins.split(",") if origin.strip()]
if any("*" in origin for origin in _cors_origins):
    raise ValueError("CORS_ORIGINS must contain exact origins")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(google_auth.router)
app.include_router(google_account.router)
app.include_router(legal.router)
app.include_router(accounts.router)
app.include_router(loan_creation.router)
app.include_router(admin.router)
app.include_router(admin_institutions.router)
app.include_router(admin_merchants.router)
app.include_router(admin_keywords.router)
app.include_router(admin_plans.router)
app.include_router(admin_saving_tips.router)
app.include_router(admin_statement_layouts.router)
app.include_router(budget_plans.router)
app.include_router(categories.router)
app.include_router(category_applies.router)
app.include_router(dashboard.router)
app.include_router(institutions.router)
app.include_router(money_plans.router)
app.include_router(notifications.router)
app.include_router(phone.router)
app.include_router(reports.router)
app.include_router(loans.router)
app.include_router(saving_tips.router)
app.include_router(search.router)
app.include_router(statement_imports.router)
app.include_router(statement_layouts.router)
app.include_router(sub_ledgers.router)
app.include_router(transactions.router)
app.include_router(transfer_reasons.router)
app.include_router(uncategorised.router)
app.include_router(users.router)


@app.get("/health")
async def health():
    settings = get_settings()

    try:
        await get_redis().ping()
        redis_status = "ok"
    except Exception:
        redis_status = "unreachable"

    try:
        get_storage_client().head_bucket(Bucket=settings.storage_bucket)
        storage_status = "ok"
    except Exception:
        storage_status = "unreachable"

    db_pool = app.state.db_pool
    try:
        if db_pool is None:
            raise RuntimeError("no pool")
        await db_pool.fetchval("SELECT 1")
        db_status = "ok"
    except Exception:
        db_status = "unreachable"

    return {
        "status": "ok",
        "env": settings.app_env,
        "redis": redis_status,
        "storage": storage_status,
        "db": db_status,
    }


@app.get("/ready")
async def readiness():
    result = await health()
    ready = all(result[service] == "ok" for service in ("db", "redis", "storage"))
    if not ready:
        result["status"] = "degraded"
    return JSONResponse(result, status_code=200 if ready else 503, headers={"Cache-Control": "no-store"})
