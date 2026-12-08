import logging
import re
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from pydantic import BaseModel, Field, computed_field, field_validator

from app.api.payee_group_models import ImportLoanSuggestion, ListParams, PayeeGroup, check_page_size, list_params
from app.core.config import get_settings
from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.queues import PARSE_JOBS_QUEUE
from app.core.redis import get_redis
from app.core.security import get_current_user_id
from app.core.storage import get_storage_client
from app.parsers import MENTOR_SACCO
from app.repositories.accounts import get_account
from app.repositories.category_suggestions import (
    get_import_for_preview,
    get_import_rows,
    get_learned_names,
    get_owner,
    get_shared_votes,
    get_user_categories,
    get_user_rules,
    get_active_import_loans,
)
from app.repositories.import_progress import delete_progress, get_progress, upsert_progress
from app.repositories.statement_imports import (
    add_import_sub_ledgers,
    create_statement_import,
    ImportStillProcessing,
    soft_delete_import,
    get_import_overlap,
    get_untracked_loan_sections,
    list_statement_imports,
    set_import_allocated,
    accept_handled_rows,
    get_import_item,
)
from app.repositories import closed_periods as closed_periods_repo
from app.services.closed_periods import PeriodClosed, assert_import_open, assert_open
from app.repositories.notifications import generate_budget_alerts
from app.services.money_plan_alerts import evaluate_plan_alerts
from app.repositories.sub_ledgers import list_sub_ledgers
from app.services.ai_categories import load_ai_context, lookup_status, queue_lookup, running_lookups
from app.services.inference import inference_enabled
from app.services.allocations import AllocationRejected, alert_groups
from app.repositories.transfer_reasons import get_user_transfer_reasons
from app.services.description_keywords import load_keyword_context
from app.services.category_suggestions import (
    apply_learned_names,
    build_handled_rows,
    build_preview_rows,
    extract_keys,
    learned_name_lookups,
    new_category_names,
    rule_lookup_pairs,
    shared_vote_lookups,
)
from app.services.directory_cache import get_directory
from app.services.import_loan_suggestions import suggest_import_loans
from app.services.import_confirm import ConfirmItem, confirm_import
from app.services.import_handling import handle_import_by_id
from app.services.import_progress import Draft, payee_keys, progress_counts
from app.services.limits import STATEMENT_IMPORTS_PER_DAY, enforce_limit
from app.services.payee_groups import (
    CARDS,
    REVIEW_TABS,
    build_groups,
    card_counts,
    count_payees,
    group_cards,
    review_tab,
    select_groups,
)
from app.services.preview_csv import build_preview_csv
from app.services.statement_files import (
    UNSUPPORTED_FILE_MESSAGE,
    IncorrectStatementPassword,
    UnreadableStatementFile,
    check_file_contents,
    check_password,
    decrypt_if_needed,
    file_type_of,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/statement-imports", tags=["statement-imports"])

MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10MB

ALLOWED_PAGE_SIZES = (5, 10, 20, 30)
ImportStatus = Literal["pending", "parsed", "failed", "needs_mapping", "awaiting_support"]
SortDir = Literal["asc", "desc"]


class _FileTyped(BaseModel):
    file_name: str

    # ab-319: pdf / csv / xlsx, from the name - the mapping wizard (ab-315)
    # skips its Table step for spreadsheets.
    @computed_field
    @property
    def file_type(self) -> str | None:
        return file_type_of(self.file_name)


class StatementImportResponse(_FileTyped):
    id: UUID
    account_id: UUID
    file_name: str
    status: str
    period_start: date | None = None
    period_end: date | None = None
    row_count: int | None = None
    error_detail: str | None = None
    created_at: datetime


class ListProgress(BaseModel):
    step: str
    reviewed_count: int
    total_count: int
    updated_at: datetime


class StatementImportListItem(_FileTyped):
    id: UUID
    account_id: UUID
    account_nickname: str
    file_name: str
    status: str
    period_start: date | None = None
    period_end: date | None = None
    row_count: int | None = None
    error_detail: str | None = None
    created_at: datetime
    # ab-265: set once the review was confirmed ("Done").
    reviewed_at: datetime | None = None
    # ab-296: set while the user is on the Review step (moved on from Allocation).
    allocated_at: datetime | None = None
    # ab-297: rows this upload created (null until parsed); 0 = already uploaded.
    added_count: int | None = None
    # ab-334: of those, rows with an allocation (null until parsed).
    allocated_count: int | None = None
    # ab-265: an unfinished review's saved progress; null when none.
    progress: ListProgress | None = None
    # ab-338: "running" while the AI suggests categories for its payees.
    ai_lookup: Literal["running"] | None = None
    # ab-168: how far the statement's lines are allocated - every live line
    # on its account dated in its period (null until parsed). A line is
    # fully allocated once its allocations cover it, "No allocation"
    # included. allocated_count above is the upload's own rows with any
    # allocation (the delete confirmation); these are about the period.
    lines_count: int | None = None
    fully_allocated_count: int | None = None
    partly_allocated_count: int | None = None
    not_allocated_count: int | None = None
    # What is left to allocate, in the account's currency.
    left_to_allocate: float | None = None
    currency: str | None = None
    # ab-169: set while the statement's period is closed.
    closed_at: datetime | None = None


def _list_item(row: dict) -> dict:
    step = row.pop("progress_step", None)
    reviewed = row.pop("progress_reviewed_count", None)
    total = row.pop("progress_total_count", None)
    updated = row.pop("progress_updated_at", None)
    if step is not None:
        # ab-296: an old saved draft ("review") belongs to what is now Allocation.
        step = "allocation" if step == "review" else step
        row["progress"] = {"step": step, "reviewed_count": reviewed, "total_count": total, "updated_at": updated}
    return row


class StatementImportListResponse(BaseModel):
    items: list[StatementImportListItem]
    total: int
    page: int
    page_size: int


class PreviewImport(_FileTyped):
    id: UUID
    account_id: UUID
    account_nickname: str
    provider: str
    file_name: str
    status: str
    period_start: date | None = None
    period_end: date | None = None
    row_count: int | None = None
    created_at: datetime
    reviewed_at: datetime | None = None


class PreviewSuggestion(BaseModel):
    # None when is_new_category: the category is created on confirm.
    category_id: UUID | None = None
    category_name: str
    is_new_category: bool
    # others = what most users chose (3+ voted, a clear leader); overrides
    # directory (the starter/admin list).
    # own_account (ab-285): money in sent by the user themselves.
    source: Literal["your_rule", "this_statement", "others", "directory", "keyword", "own_account", "ai"]
    merchant_name: str | None = None
    # ab-290: the description keyword behind it ("salary"), if any.
    keyword: str | None = None
    # ab-285: "transfer" = file as a Funds transfer; category_name then
    # holds the reason's name, and transfer_reason_id is None when the
    # reason gets created on approval.
    kind: Literal["category", "transfer"] = "category"
    transfer_reason_id: UUID | None = None
    other_account_id: UUID | None = None
    other_sub_ledger_id: UUID | None = None


class PreviewRow(BaseModel):
    suggested_loan: ImportLoanSuggestion | None = None
    transaction_id: UUID
    txn_date: date
    amount: float
    currency: str
    direction: str
    description: str | None = None
    display_name: str
    label: str | None = None
    # Same value = same payee; the UI offers one choice for the whole group.
    group_key: str | None = None
    key_kind: str | None = None
    number_kind: str | None = None
    number: str | None = None
    is_business: bool
    is_transfer_hint: bool
    # display_name was learned from other users' M-Pesa statements.
    name_learned: bool = False
    # ab-260: set on rows that never get a category suggestion, so the UI
    # can label them (borrowed money is not income; Fuliza is counted via
    # the purchase it covered; SACCO loan-ledger rows are counted once on
    # the savings ledger).
    row_kind: Literal["loan_payout", "loan_request", "overdraft_draw", "overdraft_repayment", "loan_ledger"] | None = None
    # Fuliza covered (part of) this purchase. Informational only.
    paid_with_overdraft: bool = False
    suggestion: PreviewSuggestion | None = None


class HandledRow(BaseModel):
    """ab-281: a row handled at import without asking, and why."""

    suggested_loan: ImportLoanSuggestion | None = None
    transaction_id: UUID
    txn_date: date
    amount: float
    currency: str
    direction: str
    description: str | None = None
    handled_as: Literal["charge", "loan", "transfer", "saving"]
    reason: str
    # The category it was filed under; None for loan rows that are neither
    # income nor spending, and for transfers.
    category_name: str | None = None
    # Transfers: the other leg, once the other statement is in.
    paired_transaction_id: UUID | None = None
    paired_txn_date: date | None = None
    paired_account_nickname: str | None = None


class HandledCounts(BaseModel):
    charge: int = 0
    loan: int = 0
    transfer: int = 0
    # Transfers still waiting for the other account's statement.
    unmatched_transfer: int = 0


class PreviewSummary(BaseModel):
    open_rows: int
    suggested: int
    new_categories: list[str]
    handled: HandledCounts = HandledCounts()


class StatementImportPreviewResponse(BaseModel):
    # "import" is a Python keyword, hence the alias.
    import_: PreviewImport = Field(alias="import", serialization_alias="import")
    rows: list[PreviewRow]
    handled: list[HandledRow] = []
    summary: PreviewSummary


@router.get("", response_model=StatementImportListResponse)
async def list_statement_imports_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10),
    search: str | None = Query(default=None, min_length=1),
    status_filter: ImportStatus | None = Query(default=None, alias="status"),
    account_id: UUID | None = Query(default=None),
    sort_dir: SortDir = "desc",
) -> dict:
    # Literal[5, 10, 20, 30] doesn't reliably coerce a query string ("20")
    # against int literals in Pydantic v2, so this is validated manually
    # rather than via the type annotation - matches this repo's other
    # paginated list endpoints (ab-24).
    if page_size not in ALLOWED_PAGE_SIZES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"page_size must be one of {ALLOWED_PAGE_SIZES}",
        )

    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    try:
        items, total = await list_statement_imports(
            pool,
            user_id=user_id,
            page=page,
            page_size=page_size,
            search=search,
            status=status_filter,
            account_id=account_id,
            sort_dir=sort_dir,
        )
    except Exception:
        logger.error("Unexpected error listing statement imports for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    rows = [_list_item(dict(item)) for item in items]
    running = await running_lookups([UUID(str(r["id"])) for r in rows if r["status"] == "parsed"])
    for r in rows:
        r["ai_lookup"] = "running" if UUID(str(r["id"])) in running else None
    return {"items": rows, "total": total, "page": page, "page_size": page_size}


@router.post("", response_model=StatementImportResponse, status_code=status.HTTP_201_CREATED)
async def upload_statement_endpoint(
    account_id: UUID = Form(...),
    password: str | None = Form(default=None),
    # Which of the account's sub-ledgers to import from this file (ab-119) -
    # must be empty for an account with none, and non-empty (naming only
    # this account's own sub-ledgers) for one that has them. Repeated
    # multipart fields, e.g. sub_ledger_ids=<id1>&sub_ledger_ids=<id2>.
    sub_ledger_ids: list[UUID] = Form(default=[]),
    file: UploadFile = File(...),
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    # ab-309: at the plan's statement_imports_per_day, a 429 before the file
    # is even read. Its own try: a failing check is logged, never leaked.
    try:
        await enforce_limit(pool, user_id, STATEMENT_IMPORTS_PER_DAY)
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error checking the import limit for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None

    file_name = file.filename or ""
    # ab-319: PDF, CSV and XLSX; .doc/.docx (accepted before, never read)
    # and old .xls are refused.
    file_type = file_type_of(file_name)
    if file_type is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=UNSUPPORTED_FILE_MESSAGE)

    content = await file.read()
    if len(content) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="File must be 10MB or smaller",
        )
    try:
        check_file_contents(content, file_type)
    except UnreadableStatementFile as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from None

    try:
        account = await get_account(pool, account_id=account_id, user_id=user_id)
        if account is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
        # ab-315: every institution takes uploads - a layout no stored
        # profile reads goes to the mapping wizard instead of being refused.

        account_sub_ledgers = await list_sub_ledgers(pool, account_id=account_id)
        if account_sub_ledgers:
            valid_ids = {sub_ledger["id"] for sub_ledger in account_sub_ledgers}
            if not sub_ledger_ids:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Select at least one sub-ledger to import from this statement",
                )
            if not set(sub_ledger_ids).issubset(valid_ids):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="One or more selected sub-ledgers don't belong to this account",
                )
        elif sub_ledger_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="This account has no sub-ledgers",
            )

        # Own try/except, distinct from the whole-operation catch-all below -
        # a wrong/missing password is an expected rejection that must return
        # before any row/file/queue side effects, not get swallowed by (or
        # confused with) an unrelated unexpected error.
        try:
            check_password(content=content, filename=file_name, password=password)
        except IncorrectStatementPassword as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Incorrect statement password",
            ) from exc

        # Strips PDF encryption before storing - the password itself is
        # never persisted (see check_password's docstring), but the file
        # still needs to be readable later without it (ab-39's parser).
        content = decrypt_if_needed(content=content, filename=file_name, password=password)

        import_id = uuid4()
        storage_key = f"statements/{import_id}/{file_name}"

        settings = get_settings()
        get_storage_client().put_object(
            Bucket=settings.storage_bucket, Key=storage_key, Body=content
        )

        statement_import = await create_statement_import(
            pool,
            import_id=import_id,
            account_id=account_id,
            file_name=file_name,
            storage_key=storage_key,
        )

        # Persisted before enqueueing - the worker picks the job up in a
        # separate process and needs a durable record of which
        # sub-ledgers were selected, not just the transient job message.
        await add_import_sub_ledgers(pool, import_id=import_id, sub_ledger_ids=sub_ledger_ids)

        await get_redis().lpush(PARSE_JOBS_QUEUE, str(import_id))
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error uploading statement for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return statement_import


async def _handle_if_needed(pool: asyncpg.Pool, statement_import: dict) -> None:
    """ab-281: imports parsed before handling existed (or whose handling
    failed in the worker) are handled once, the first time their review
    opens. A failure is logged and the review opens anyway."""
    if statement_import.get("handled_at") is not None or statement_import.get("reviewed_at") is not None:
        return
    try:
        await handle_import_by_id(
            pool, import_id=statement_import["id"], secret=get_settings().suggestion_key_secret
        )
    except Exception:
        logger.error("Handling rows failed for import %s", statement_import["id"], exc_info=True)


async def _load_preview(pool: asyncpg.Pool, *, import_id: UUID, user_id: UUID) -> dict:
    """Everything the preview and its CSV are built from. Raises the 404 /
    409 / 500 HTTPExceptions both endpoints share."""
    try:
        statement_import = await get_import_for_preview(pool, import_id=import_id, user_id=user_id)
        if statement_import is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Statement import not found")
        if statement_import["status"] != "parsed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This statement hasn't finished processing yet",
            )
        await _handle_if_needed(pool, statement_import)

        rows = await get_import_rows(
            pool,
            import_id=import_id,
            account_id=statement_import["account_id"],
            period_start=statement_import["period_start"],
            period_end=statement_import["period_end"],
        )
        keys = extract_keys(
            rows, provider=statement_import["provider"], secret=get_settings().suggestion_key_secret
        )
        directory = await get_directory(pool)
        # Rows showing only a Till/Paybill borrow the name other users' M-Pesa
        # statements printed for it (ab-253 PR 4).
        learned = await get_learned_names(pool, numbers=learned_name_lookups(rows, keys, directory))
        keys = apply_learned_names(rows, keys, learned, directory)
        rules = await get_user_rules(pool, user_id=user_id, pairs=rule_lookup_pairs(keys.values(), directory))
        categories = await get_user_categories(pool, user_id=user_id)
        name_keys, number_keys = shared_vote_lookups(rows, keys, directory)
        shared_votes = await get_shared_votes(pool, name_keys=name_keys, number_keys=number_keys)
        keywords = await load_keyword_context(pool, user_id=user_id, rows=rows)
        reasons = await get_user_transfer_reasons(pool, user_id=user_id)
        owner = await get_owner(pool, user_id=user_id)
        loans = await get_active_import_loans(pool, user_id=user_id) if rows else []
        ai = await load_ai_context(pool, user_id=user_id, rows=rows, keys=keys, categories=categories)
        # ab-336: an older import (or one whose lookup failed) is looked up once.
        if ai.missing:
            await queue_lookup(import_id)
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Unexpected error building preview for import %s, user %s", import_id, user_id, exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    preview_rows = build_preview_rows(
        rows, keys=keys, rules=rules, directory=directory, categories=categories, shared_votes=shared_votes,
        keywords=keywords, reasons=reasons, owner=owner, ai=ai,
    )
    loan_suggestions = suggest_import_loans(
        rows, keys=keys, rules=rules, directory=directory, categories=categories, preview=preview_rows, loans=loans,
    )
    for row in rows:
        row["suggested_loan"] = loan_suggestions.get(row["id"])
    for row in preview_rows:
        row["suggested_loan"] = loan_suggestions.get(row["transaction_id"])
    return {
        "import": statement_import,
        "rows": rows,
        "keys": keys,
        "categories": categories,
        "preview_rows": preview_rows,
    }


def _require_pool(pool: asyncpg.Pool | None) -> None:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )


@router.get(
    "/{import_id}/preview",
    response_model=StatementImportPreviewResponse,
    response_model_by_alias=True,
)
async def preview_statement_import_endpoint(
    import_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """The import's open rows (nothing allocated yet, not a transfer) with
    a suggested category each where one is known (ab-253). Read-only:
    categories are only saved by the confirm step."""
    _require_pool(pool)
    loaded = await _load_preview(pool, import_id=import_id, user_id=user_id)
    preview_rows = loaded["preview_rows"]
    handled = build_handled_rows(loaded["rows"], categories=loaded["categories"])
    counts = Counter(r["handled_as"] for r in handled)
    return {
        "import": loaded["import"],
        "rows": preview_rows,
        "handled": handled,
        "summary": {
            "open_rows": len(preview_rows),
            "suggested": sum(1 for r in preview_rows if r["suggestion"]),
            "new_categories": new_category_names(preview_rows),
            "handled": {
                **counts,
                "unmatched_transfer": sum(
                    1 for r in handled if r["handled_as"] == "transfer" and r["paired_transaction_id"] is None
                ),
            },
        },
    }


class ReviewTabCounts(BaseModel):
    decide: int
    decided: int
    sorted: int
    handled: int
    # ab-335: handled at import and accepted.
    accepted: int = 0


class CardCounts(BaseModel):
    """ab-335: statement rows per Allocation card."""
    pending: int
    suggested: int
    approved: int


class ReviewGroupsResponse(BaseModel):
    items: list[PayeeGroup]
    total: int
    page: int
    page_size: int
    # Payee groups per tab, whatever the filters.
    counts: ReviewTabCounts
    # Statement rows per tab - the review's stat cards and progress (ab-283).
    row_counts: ReviewTabCounts
    # ab-335: statement rows per card - Pending / Suggested / Approved.
    card_counts: CardCounts
    # Groups with rows to accept, whatever the filters - "Accept all N
    # suggestions" (ab-283; ab-335 adds rows handled at import).
    suggested: int
    # ab-336: an AI lookup of this upload's business payees is queued or
    # running - the review says so and fetches again shortly.
    ai_pending: bool = False
    # ab-338: the last lookup got no answers - suggestions unavailable for now.
    ai_failed: bool = False
    # ab-345: payees still waiting on an AI answer.
    ai_missing: int = 0


def _ai_flags(lookup: dict) -> dict:
    return {"ai_pending": lookup["state"] == "running", "ai_failed": lookup["state"] == "failed"}


@router.get("/{import_id}/groups", response_model=ReviewGroupsResponse)
async def review_groups_endpoint(
    import_id: UUID,
    tab: Literal[
        "all", "approved", "decide", "decided", "sorted", "handled", "accepted", "pending", "suggested"
    ] = Query(default="decide"),
    handled_as: Literal["charge", "loan", "transfer", "saving"] | None = Query(default=None),
    params: ListParams = Depends(list_params),
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """The review's payee table (ab-282): one tab of the import's rows,
    grouped by payee. decide = still open (with suggestions); decided =
    filed from this review (each group's apply_id undoes it); sorted =
    categorised some other way; handled = handled at import (ab-281);
    all = every group, each carrying its status, Pending first; approved =
    decided + sorted + accepted (ab-289, ab-335); pending / suggested = the
    ab-335 cards (open rows without / with a suggestion; suggested also takes
    rows handled at import not accepted yet).
    handled_as narrows to rows handled that way."""
    check_page_size(params)
    _require_pool(pool)
    loaded = await _load_preview(pool, import_id=import_id, user_id=user_id)
    all_groups, by_tab = _review_groups(loaded)

    def in_tab(g: dict, t: str) -> bool:
        if t == "all":
            return True
        if t in CARDS:
            return t in group_cards(g)
        return t in g["statuses"]

    items, total = select_groups(
        [g for g in all_groups if in_tab(g, tab)],
        **params.model_dump(), handled_as=handled_as,
    )
    return {
        "items": items,
        "total": total,
        "page": params.page,
        "page_size": params.page_size,
        "counts": {t: count_payees([g for g in all_groups if in_tab(g, t)]) for t in REVIEW_TABS},
        "row_counts": {t: len(rows) for t, rows in by_tab.items()},
        "card_counts": card_counts(all_groups),
        **_ai_flags(await lookup_status(import_id)),
        "suggested": sum(1 for g in all_groups if "suggested" in group_cards(g)),
        "ai_missing": count_payees([g for g in all_groups if g.get("ai_missing")]),
    }


class AiLookupResponse(BaseModel):
    queued: bool
    ai_pending: bool


AI_UNAVAILABLE = "AI suggestions are unavailable right now"


@router.post("/{import_id}/ai-lookup", response_model=AiLookupResponse, status_code=status.HTTP_202_ACCEPTED)
async def ask_ai_again_endpoint(
    import_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """ab-345: ask the AI again about this upload's payees it hasn't
    answered (a failed or partial lookup), now rather than after the
    retry timer. Only missing answers are asked; a no-op while a lookup
    runs. The Allocation step polls /groups until ai_pending clears."""
    _require_pool(pool)
    try:
        statement_import = await get_import_for_preview(pool, import_id=import_id, user_id=user_id)
    except Exception:
        logger.error("Unexpected error loading import %s for an AI retry, user %s", import_id, user_id,
                     exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None
    if statement_import is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Statement import not found")
    if not inference_enabled():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=AI_UNAVAILABLE)
    queued = await queue_lookup(import_id, fresh=True)
    return {"queued": queued, "ai_pending": (await lookup_status(import_id))["state"] == "running"}


class ImportReviewResponse(BaseModel):
    # Every payee group and line, unpaged; the Review step lists the lines.
    items: list[PayeeGroup]
    row_counts: ReviewTabCounts


@router.get("/{import_id}/review", response_model=ImportReviewResponse)
async def import_review_endpoint(
    import_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """ab-296: the Review step - every row of the import with what it was
    allocated as (built like the Allocation table), for the read-only
    table and its CSV. Only ever the importer's own rows."""
    _require_pool(pool)
    loaded = await _load_preview(pool, import_id=import_id, user_id=user_id)
    all_groups, by_tab = _review_groups(loaded)
    return {"items": all_groups, "row_counts": {t: len(rows) for t, rows in by_tab.items()}}


def _review_groups(loaded: dict) -> tuple[list[dict], dict[str, list[dict]]]:
    """Every payee group of an import, each carrying its status, and the
    import's rows by review tab."""
    by_tab: dict[str, list[dict]] = {t: [] for t in REVIEW_TABS}
    for row in loaded["rows"]:
        by_tab[review_tab(row)].append(row)
    preview = {p["transaction_id"]: p for p in loaded["preview_rows"]}
    names = {c["id"]: c["name"] for c in loaded["categories"]}
    types = {c["id"]: c["type"] for c in loaded["categories"]}
    entry_types = {c["id"]: c.get("entry_type") for c in loaded["categories"]}
    # One row per payee across Pending and Approved (ab-292); handled rows
    # group on their own.
    not_handled = [r for t in ("decide", "decided", "sorted") for r in by_tab[t]]
    all_groups = build_groups(
        not_handled, keys=loaded["keys"], preview=preview, category_names=names, with_status=True,
        category_types=types, category_entry_types=entry_types,
    ) + build_groups(by_tab["handled"] + by_tab["accepted"], keys=loaded["keys"], category_names=names, with_status=True,
                     category_types=types, category_entry_types=entry_types)
    return all_groups, by_tab


@router.get("/{import_id}/preview.csv", response_class=Response)
async def preview_statement_import_csv_endpoint(
    import_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> Response:
    """The preview as a CSV download (ab-253): every row the statement
    covers, with its suggestion while open and its chosen category once
    categorised, to compare with the user's own records."""
    _require_pool(pool)
    loaded = await _load_preview(pool, import_id=import_id, user_id=user_id)
    content = build_preview_csv(
        loaded["rows"],
        preview_rows=loaded["preview_rows"],
        categories=loaded["categories"],
        keys=loaded["keys"],
    )
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", loaded["import"]["file_name"].rsplit(".", 1)[0]).strip("-") or "statement"
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{stem}-suggestions.csv"'},
    )


def _blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


class ConfirmItemRequest(BaseModel):
    transaction_id: UUID
    loan_id: UUID | None = None
    # Exactly one of category_id / new_category_name (checked in the
    # handler, like bulk-allocate's shape check).
    category_id: UUID | None = None
    new_category_name: str | None = None
    # The user's private "Who is this?" for the payee.
    label: str | None = None
    # Only for rows showing an account reference (NCBA PayBill rows).
    user_entered_paybill: str | None = Field(default=None, pattern=r"^[0-9]{5,8}$")

    @field_validator("new_category_name", "label", mode="before")
    @classmethod
    def _strip(cls, value):
        return _blank_to_none(value) if isinstance(value, str) else value

    @field_validator("new_category_name")
    @classmethod
    def _name_length(cls, value):
        if value is not None and len(value) > 60:
            raise ValueError("Category name must be 60 characters or fewer")
        return value

    @field_validator("label")
    @classmethod
    def _label_length(cls, value):
        if value is not None and len(value) > 40:
            raise ValueError("Label must be 40 characters or fewer")
        return value


class ConfirmRequest(BaseModel):
    # ab-282: may be empty - categories applied as the user went
    # (/category-applies) are already saved, so "Done" just finishes.
    items: list[ConfirmItemRequest] = Field(default_factory=list, max_length=5000)


class CreatedCategory(BaseModel):
    id: UUID
    name: str
    type: str


class ConfirmResponse(BaseModel):
    allocated: list[UUID]
    # Rows already fully allocated (e.g. confirmed in an earlier sitting).
    skipped: list[UUID]
    created_categories: list[CreatedCategory]
    # Rows that taught the user's rules.
    learned: int
    reviewed_at: datetime | None = None


@router.post("/{import_id}/confirm", response_model=ConfirmResponse)
async def confirm_statement_import_endpoint(
    import_id: UUID,
    body: ConfirmRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """Saves the categories chosen in the preview (ab-253): creates any new
    categories, allocates the rows, learns the user's rules and shared-list
    votes, and marks the import reviewed - all in one transaction. Rows
    left out stay unreconciled; confirming again later is fine."""
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    seen: set[UUID] = set()
    for entry in body.items:
        if (entry.category_id is None) == (entry.new_category_name is None):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Each row needs exactly one of category_id or new_category_name",
            )
        if entry.transaction_id in seen:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="A row appears more than once",
            )
        seen.add(entry.transaction_id)

    try:
        statement_import = await get_import_for_preview(pool, import_id=import_id, user_id=user_id)
        if statement_import is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Statement import not found")
        if statement_import["status"] != "parsed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This statement hasn't finished processing yet",
            )

        async with pool.acquire() as conn:
            async with conn.transaction():
                result = await confirm_import(
                    conn,
                    user_id=user_id,
                    statement_import=statement_import,
                    items=[ConfirmItem(**entry.model_dump()) for entry in body.items],
                    secret=get_settings().suggestion_key_secret,
                )
    except AllocationRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error confirming import %s, user %s", import_id, user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    # After commit, same as bulk-allocate (ab-77): a failure here is logged,
    # never undoes the saved categories.
    try:
        for (category_id, txn_date, currency), amount in alert_groups(
            result.plan, result.transactions_by_id
        ).items():
            await generate_budget_alerts(
                pool,
                user_id=user_id,
                category_id=category_id,
                txn_date=txn_date,
                currency=currency,
                new_amount=amount,
            )
    except Exception:
        logger.error("Unexpected error generating budget alerts after confirm, user %s", user_id, exc_info=True)

    try:
        await evaluate_plan_alerts(pool, user_id=user_id)
    except Exception:
        logger.exception("Could not evaluate Planner spending alerts for user %s", user_id)

    return {
        "allocated": result.allocated,
        "skipped": result.skipped,
        "created_categories": result.created_categories,
        "learned": result.learned,
        "reviewed_at": result.reviewed_at,
    }


# --- saved progress (ab-265) ------------------------------------------------
# The upload wizard (ab-266) saves the review as the user goes so it can be
# resumed on any device; the uploads list (ab-267) shows "N of M". The row
# is deleted on confirm (reviewed_at records "finished") or on discard.

# ab-296: Upload, Processing, Allocation, Review, Finish import ("done").
# ab-315: "layout" while the uploader maps an unknown layout, then
# "awaiting_support" if they asked for help with it.
ProgressStep = Literal["processing", "layout", "awaiting_support", "allocation", "review", "failed", "done"]


class DetectedLoanSection(BaseModel):
    sub_ledger_id: UUID
    name: str
    lender: str
    currency: str
    balance: Decimal | None
    balance_date: date | None


class ProgressResponse(BaseModel):
    loan_sections: list[DetectedLoanSection] = Field(default_factory=list)
    step: ProgressStep
    draft: Draft
    reviewed_count: int
    total_count: int
    updated_at: datetime | None = None
    # Why the parse failed, for the wizard's Processing step (ab-266).
    error_detail: str | None = None
    # ab-297, once parsed: rows this upload added, rows an earlier upload
    # had already recorded, and that earlier upload. added_count 0 = the
    # statement was already uploaded.
    added_count: int | None = None
    already_count: int | None = None
    already_recorded_by: "RecordedBy | None" = None
    # ab-329: where the upload's rows go, so the wizard can return there.
    # sub_ledger_id only when the upload was for exactly one sub-ledger.
    account_id: UUID | None = None
    sub_ledger_id: UUID | None = None
    # ab-330: the uploaded file's name, shown when going Back to Upload.
    file_name: str | None = None
    # ab-338, once parsed: the AI category lookup ("running" or "failed",
    # null when done or none) and how many payees it asks about, once known.
    ai_lookup: Literal["running", "failed"] | None = None
    ai_lookup_payees: int | None = None


class RecordedBy(BaseModel):
    import_id: UUID
    file_name: str | None = None
    uploaded_at: datetime | None = None


class SaveProgressRequest(BaseModel):
    # Only the review step holds anything to save; processing/failed/done
    # come from the import itself. ab-268 adds "transfers".
    step: Literal["review"]
    draft: Draft


def _shown_error(statement_import: dict) -> str | None:
    """Why it failed, or why a saved layout sent it back to Columns."""
    if statement_import["status"] in ("failed", "needs_mapping"):
        return statement_import.get("error_detail")
    return None


def _derived_step(statement_import: dict) -> str:
    if statement_import["status"] == "pending":
        return "processing"
    if statement_import["status"] == "failed":
        return "failed"
    if statement_import["status"] == "needs_mapping":
        return "layout"
    if statement_import["status"] == "awaiting_support":
        return "awaiting_support"
    if statement_import.get("reviewed_at"):
        return "done"
    return "review" if statement_import.get("allocated_at") else "allocation"


async def _owned_import(pool: asyncpg.Pool, *, import_id: UUID, user_id: UUID) -> dict:
    statement_import = await get_import_for_preview(pool, import_id=import_id, user_id=user_id)
    if statement_import is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Statement import not found")
    return statement_import


def _destination(statement_import: dict) -> dict:
    return {
        "account_id": statement_import.get("account_id"),
        "sub_ledger_id": statement_import.get("sub_ledger_id"),
        "file_name": statement_import.get("file_name"),
    }


@router.get("/{import_id}/progress", response_model=ProgressResponse)
async def get_import_progress_endpoint(
    import_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    _require_pool(pool)
    try:
        statement_import = await _owned_import(pool, import_id=import_id, user_id=user_id)
        loan_sections = []
        if statement_import["status"] == "parsed" and statement_import["provider"] == MENTOR_SACCO:
            loan_sections = await get_untracked_loan_sections(pool, import_id=import_id, user_id=user_id)
        saved = await get_progress(pool, import_id=import_id)
        overlap = (
            await get_import_overlap(pool, import_id=import_id) if statement_import["status"] == "parsed" else None
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error loading progress for import %s, user %s", import_id, user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None
    lookup = await lookup_status(import_id) if statement_import["status"] == "parsed" else None
    counts = {
        **_destination(statement_import),
        "loan_sections": loan_sections,
        "ai_lookup": lookup["state"] if lookup else None,
        "ai_lookup_payees": lookup["payees"] if lookup else None,
        "added_count": overlap["added_count"] if overlap else None,
        "already_count": overlap["already_count"] if overlap else None,
        "already_recorded_by": overlap["earlier"] if overlap else None,
    }
    if saved is not None:
        # The import says which step it's on (ab-296); an old draft only adds counts.
        return {**saved, **counts, "step": _derived_step(statement_import), "error_detail": _shown_error(statement_import)}
    return {
        "step": _derived_step(statement_import),
        "draft": Draft(),
        "reviewed_count": 0,
        "total_count": 0,
        "error_detail": _shown_error(statement_import),
        **counts,
    }


@router.put("/{import_id}/progress", response_model=ProgressResponse)
async def save_import_progress_endpoint(
    import_id: UUID,
    body: SaveProgressRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """Replaces the whole saved draft. Last save wins."""
    _require_pool(pool)
    try:
        statement_import = await _owned_import(pool, import_id=import_id, user_id=user_id)
        if statement_import["status"] != "parsed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="This statement hasn't finished processing yet"
            )
        rows = await get_import_rows(
            pool,
            import_id=import_id,
            account_id=statement_import["account_id"],
            period_start=statement_import["period_start"],
            period_end=statement_import["period_end"],
        )
        keys = extract_keys(rows, provider=statement_import["provider"], secret=get_settings().suggestion_key_secret)
        draft = body.draft
        row_ids = {row["id"] for row in rows}
        if not set(draft.rows) <= row_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="A saved row isn't part of this statement"
            )
        payees = payee_keys(rows, keys)
        if not (set(draft.labels) | set(draft.paybills)) <= payees:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="A saved payee isn't part of this statement"
            )
        picked = {entry.category_id for entry in draft.rows.values() if entry.category_id is not None}
        if picked:
            own = {category["id"] for category in await get_user_categories(pool, user_id=user_id)}
            if not picked <= own:
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unknown category")
        reviewed_count, total_count = progress_counts(rows, keys, draft.model_dump())
        saved = await upsert_progress(
            pool,
            import_id=import_id,
            step=body.step,
            draft=draft.model_dump(mode="json"),
            reviewed_count=reviewed_count,
            total_count=total_count,
        )
        return {**saved, **_destination(statement_import), "step": _derived_step(statement_import)}
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error saving progress for import %s, user %s", import_id, user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None


@router.delete("/{import_id}/progress", status_code=status.HTTP_204_NO_CONTENT)
async def discard_import_progress_endpoint(
    import_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> Response:
    """Discard: drops the saved picks only. The transactions stay and can
    still be categorised later."""
    _require_pool(pool)
    try:
        await _owned_import(pool, import_id=import_id, user_id=user_id)
        await delete_progress(pool, import_id=import_id)
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error discarding progress for import %s, user %s", import_id, user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- ab-296: Allocation <-> Review ---------------------------------------------


class StepRequest(BaseModel):
    step: Literal["allocation", "review"]


class StepResponse(BaseModel):
    step: Literal["allocation", "review"]


@router.put("/{import_id}/step", response_model=StepResponse)
async def set_import_step_endpoint(
    import_id: UUID,
    body: StepRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """Moves the upload wizard between Allocation and Review, so a resumed
    import lands where the user left it. Finishing is still POST /confirm."""
    _require_pool(pool)
    try:
        statement_import = await _owned_import(pool, import_id=import_id, user_id=user_id)
        if statement_import["status"] != "parsed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="This statement hasn't finished processing yet"
            )
        # ab-346: rows may be left Not allocated - they wait in Uncategorised.
        await set_import_allocated(pool, import_id=import_id, allocated=body.step == "review")
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error moving import %s to %s, user %s", import_id, body.step, user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None
    return {"step": body.step}


# --- ab-335: accepting rows handled at import ------------------------------------


class AcceptHandledRequest(BaseModel):
    # The rows to accept; all of the upload's handled rows when left out.
    transaction_ids: list[UUID] | None = Field(default=None, max_length=5000)


class AcceptHandledResponse(BaseModel):
    accepted: int


@router.post("/{import_id}/handled/accept", response_model=AcceptHandledResponse)
async def accept_handled_endpoint(
    import_id: UUID,
    body: AcceptHandledRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """ab-335: the user agrees with how rows were handled at import (a
    charge, an own transfer, a loan, saving): they move from Suggested to
    Approved. Only this upload's own handled rows; others are skipped."""
    _require_pool(pool)
    try:
        await _owned_import(pool, import_id=import_id, user_id=user_id)
        loaded = await _load_preview(pool, import_id=import_id, user_id=user_id)
        handled = [r["id"] for r in loaded["rows"] if review_tab(r) == "handled"]
        if body.transaction_ids is not None:
            wanted = set(body.transaction_ids)
            handled = [i for i in handled if i in wanted]
        if handled:
            await assert_open(pool, handled)
        handled_ids = set(handled)
        presets = {r["id"]: r["suggested_loan"] for r in loaded["rows"]
                   if r.get("suggested_loan") and r["id"] in handled_ids}
        accepted = await accept_handled_rows(
            pool, transaction_ids=handled, **({"loan_presets": presets, "user_id": user_id} if presets else {}),
        ) if handled else 0
    except PeriodClosed as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error accepting handled rows of import %s, user %s", import_id, user_id,
                     exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None
    return {"accepted": accepted}


# --- ab-297 / ab-334: deleting an upload ----------------------------------------


@router.delete("/{import_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_statement_import_endpoint(
    import_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> Response:
    """ab-334: deletes an upload and the transactions it added - a soft
    delete, so they drop out of everything the user sees while the records
    are kept (as is the stored file). Allocated rows go too. Refused while
    the upload is still being read. ab-301: its allocation batches move to
    an earlier upload holding their rows first."""
    _require_pool(pool)
    try:
        statement_import = await _owned_import(pool, import_id=import_id, user_id=user_id)
        if statement_import["status"] == "pending":
            raise ImportStillProcessing()
        # ab-169: deleting would take rows out of a closed period.
        await assert_import_open(pool, import_id=import_id)
        removed = await soft_delete_import(pool, import_id=import_id)
        if removed is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Statement import not found")
    except ImportStillProcessing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This statement hasn't finished processing yet"
        ) from None
    except PeriodClosed as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error deleting import %s, user %s", import_id, user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None
    logger.info("Deleted import %s (%d transactions), user %s", import_id, removed, user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- ab-169: closing and reopening a statement's period ---------------------


class LinesStillToAllocate(Exception):
    def __init__(self, count: int):
        super().__init__(count)
        self.count = count


@router.post("/{import_id}/close", response_model=StatementImportListItem)
async def close_period_endpoint(
    import_id: UUID,
    confirmed_unallocated_count: int = Query(default=0, ge=0),
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """Lock a finished period after confirming the current number of outstanding rows."""
    _require_pool(pool)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                item = await get_import_item(conn, import_id=import_id, user_id=user_id)
                if item is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Statement import not found")
                if item["closed_at"] is not None:
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This period is already locked")
                if item["status"] != "parsed" or item["period_start"] is None or item["period_end"] is None:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Only a statement with a known period can be locked",
                    )
                if item["reviewed_at"] is None:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Finish this import first"
                    )
                left = (item["lines_count"] or 0) - (item["fully_allocated_count"] or 0)
                if left and left != confirmed_unallocated_count:
                    raise LinesStillToAllocate(left)
                closed = await closed_periods_repo.close_period(conn, statement_import=item, user_id=user_id)
                if closed is None:
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This period is already locked")
                item = await get_import_item(conn, import_id=import_id, user_id=user_id)
    except LinesStillToAllocate as exc:
        noun = "line is" if exc.count == 1 else "lines are"
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{exc.count} {noun} still to allocate"
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error closing the period of import %s, user %s", import_id, user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None
    logger.info("Closed the period of import %s, user %s", import_id, user_id)
    return _list_item(item)


@router.post("/{import_id}/reopen", response_model=StatementImportListItem)
async def reopen_period_endpoint(
    import_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """Reopens a closed statement period; its lines can change again."""
    _require_pool(pool)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                item = await get_import_item(conn, import_id=import_id, user_id=user_id)
                if item is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Statement import not found")
                if not await closed_periods_repo.reopen_period(conn, import_id=import_id, user_id=user_id):
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This period isn't locked")
                item = await get_import_item(conn, import_id=import_id, user_id=user_id)
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error reopening the period of import %s, user %s", import_id, user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None
    logger.info("Reopened the period of import %s, user %s", import_id, user_id)
    return _list_item(item)
