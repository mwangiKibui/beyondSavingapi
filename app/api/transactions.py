import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import get_current_user_id
from app.api.accounts import _validate_provider
from app.api.category_applies import (
    AllocationChoiceRequest,
    CreatedAccount,
    CreatedCategory,
    alerts_after_apply,
    check_choice,
)
from app.repositories.accounts import get_account, get_accounts_by_ids
from app.repositories.categories import get_categories_by_ids
from app.repositories.notifications import generate_budget_alerts
from app.services.money_plan_alerts import evaluate_plan_alerts
from app.repositories.statement_imports import get_import_owned_by_user
from app.repositories.sub_ledgers import get_sub_ledgers_by_ids, list_sub_ledgers
from app.repositories.transactions import (
    delete_allocation,
    delete_allocations_for_transaction,
    get_allocations,
    get_transaction,
    get_transactions_with_allocated,
    insert_allocations,
    insert_bulk_allocations,
    insert_manual_transactions,
    list_transactions,
    lock_allocation_rows,
    update_allocation,
)
from app.repositories.row_handling import get_or_create_transfer_reason
from app.repositories.transfer_reasons import BETWEEN_MY_ACCOUNTS, get_transfer_reasons_by_ids
from app.services.import_handling import HandlingRejected, change_handled_category, undo_handling
from app.services.category_applies import ApplyGroup, apply_groups, edit_allocation
from app.services.transaction_delete import delete_manual_transaction, restore_manual_transaction
from app.services.rule_updates import RuleChoice, TransferPreference, remember_preferred
from app.services.closed_periods import CLOSED_PERIOD, closed_ids
from app.repositories import closed_periods as closed_periods_repo
from app.repositories.category_suggestions import get_user_categories
from app.services.plan_entry_links import (
    PlanEntryLinkKind, has_plan_for_transaction, split_link_kind, suggest_plan_entries, validate_open_plan_link, validate_plan_entry_link,
)
from app.services.row_kind import is_debt_ledger
from app.services.loan_allocations import (
    LoanLink, LoanRole, default_repayment_category, owned_loans, validate_category, validate_link,
)
from app.services.allocations import (
    CATEGORY_TYPE_FOR_DIRECTION,
    AllocationRejected,
    alert_groups,
    plan_bulk_allocation,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/transactions", tags=["transactions"])

ALLOWED_PAGE_SIZES = (5, 10, 20, 30)
Direction = Literal["in", "out"]
ReconciliationStatus = Literal["reconciled", "partial", "unreconciled"]
# expense categories only ever apply to a money-out transaction, income
# only to money-in (ab-60) - category_id: null (reconciled, no category,
# ab-124) skips this check entirely, since there's no type to compare.
_CATEGORY_TYPE_FOR_DIRECTION = CATEGORY_TYPE_FOR_DIRECTION
SortBy = Literal["txn_date", "amount"]
SortDir = Literal["asc", "desc"]


class TransactionListItem(BaseModel):
    id: UUID
    account_id: UUID
    txn_date: date
    amount: float
    currency: str
    direction: str
    counterparty: str | None = None
    description: str | None = None
    balance_after: float | None = None
    status: str
    import_id: UUID | None = None
    sub_ledger_id: UUID | None = None
    sub_ledger_name: str | None = None


class TransactionListRow(TransactionListItem):
    category_names: list[str] = Field(default_factory=list)
    transfer_names: list[str] = Field(default_factory=list)
    has_no_category: bool = False


class TransactionListResponse(BaseModel):
    items: list[TransactionListRow]
    total: int
    page: int
    page_size: int


@router.get("", response_model=TransactionListResponse)
async def list_transactions_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    account_id: UUID | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    direction: Direction | None = None,
    status_filter: ReconciliationStatus | None = Query(default=None, alias="status"),
    import_id: UUID | None = Query(default=None),
    search: str | None = Query(default=None, min_length=1),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10),
    sort_by: SortBy = "txn_date",
    sort_dir: SortDir = "desc",
    repayment_for_loan_id: UUID | None = Query(default=None),
) -> dict:
    # Literal[5, 10, 20, 30] doesn't reliably coerce a query string ("20")
    # against int literals in Pydantic v2, so this is validated manually
    # rather than via the type annotation - matches this repo's other
    # paginated list endpoints (ab-24/ab-87).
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
        if account_id is not None:
            account = await get_account(pool, account_id=account_id, user_id=user_id)
            if account is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

        if import_id is not None:
            owned_import = await get_import_owned_by_user(pool, import_id=import_id, user_id=user_id)
            if owned_import is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Import not found")

        repayment_filter = {}
        if repayment_for_loan_id:
            loans = await owned_loans(pool, user_id, {repayment_for_loan_id})
            loan = loans[repayment_for_loan_id]
            if loan["kind"] != "loan" or loan["status"] != "active":
                raise HTTPException(422, "Choose an active loan.")
            repayment_filter["repayment_currency"] = loan["currency"]
        items, total = await list_transactions(
            pool,
            user_id=user_id,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
            direction=direction,
            status=status_filter,
            import_id=import_id,
            search=search,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_dir=sort_dir, **repayment_filter,
        )
    except AllocationRejected as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error listing transactions for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return {"items": items, "total": total, "page": page, "page_size": page_size}


class AllocationItem(BaseModel):
    money_plan_entry_id: UUID | None = None
    money_plan_id: UUID | None = None
    loan_id: UUID | None = None
    loan_role: LoanRole | None = None
    excluded_from_income_and_spending: bool = False
    id: UUID
    category_id: UUID | None = None
    category_name: str | None = None
    # ab-286: money in under an expense category - it lowers that
    # category's spending.
    is_refund: bool = False
    # Transfer-shaped split fields (ab-134) - all None for an ordinary
    # categorized/no-category allocation. Source names are resolved here
    # (not just ids) so the frontend can render a transfer-shaped split
    # without a second round-trip.
    transfer_reason_id: UUID | None = None
    transfer_reason_name: str | None = None
    source_account_id: UUID | None = None
    source_account_name: str | None = None
    source_sub_ledger_id: UUID | None = None
    source_sub_ledger_name: str | None = None
    source_description: str | None = None
    amount: float
    currency: str
    original_amount: float
    original_currency: str
    note: str | None = None
    created_at: datetime


class TransactionDetailResponse(TransactionListItem):
    allocations: list[AllocationItem]
    # ab-169: the closed statement whose period holds this date (null when
    # open) - the UI offers to reopen it before an edit.
    closed_import_id: UUID | None = None


async def _refuse_if_closed(pool: asyncpg.Pool, transaction_ids: list[UUID]) -> None:
    """ab-169: 409 when any of these rows is dated in a closed period."""
    if await closed_ids(pool, transaction_ids):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=CLOSED_PERIOD)


@router.get("/{transaction_id}", response_model=TransactionDetailResponse)
async def get_transaction_endpoint(
    transaction_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    try:
        transaction = await get_transaction(pool, transaction_id=transaction_id, user_id=user_id)
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")

        allocations = await get_allocations(pool, transaction_id=transaction_id)
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error fetching transaction %s for user %s", transaction_id, user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return {**transaction, "allocations": allocations}


class PlanEntrySuggestion(BaseModel):
    id: UUID
    plan_id: UUID
    plan_name: str | None
    starts_at: datetime
    ends_at: datetime
    label: str | None = None
    amount: Decimal | None = None
    currency: str
    entry_type: str
    category_id: UUID | None = None
    loan_id: UUID | None = None


class PlanEntrySuggestionsResponse(BaseModel):
    has_plan: bool = False
    items: list[PlanEntrySuggestion]


@router.get("/{transaction_id}/plan-entry-suggestions", response_model=PlanEntrySuggestionsResponse)
async def plan_entry_suggestions_endpoint(
    transaction_id: UUID,
    kind: PlanEntryLinkKind | None = None,
    category_id: UUID | None = None,
    loan_id: UUID | None = None,
    amount: Decimal | None = Query(default=None, gt=0),
    prefer_shorter_window: bool = False,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(503, GENERIC_ERROR_MESSAGE)
    try:
        transaction = await get_transaction(pool, transaction_id=transaction_id, user_id=user_id)
        if transaction is None:
            raise HTTPException(404, "Transaction not found")
        if kind is None:
            return {"items": [], "has_plan": await has_plan_for_transaction(pool, user_id=user_id, transaction=transaction)}
        items = await suggest_plan_entries(
            pool, user_id=user_id, transaction=transaction, kind=kind,
            category_id=category_id, loan_id=loan_id, amount=amount,
            **({"prefer_shorter_window": True} if prefer_shorter_window else {}),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Could not suggest plan entries for transaction %s", transaction_id)
        raise HTTPException(500, GENERIC_ERROR_MESSAGE) from None
    return {"items": items, "has_plan": bool(items)}


@router.get("/plan-entry-suggestions/draft", response_model=PlanEntrySuggestionsResponse)
async def draft_plan_entry_suggestions_endpoint(
    account_id: UUID,
    txn_date: date,
    direction: Direction,
    sub_ledger_id: UUID | None = None,
    kind: PlanEntryLinkKind | None = None,
    category_id: UUID | None = None,
    loan_id: UUID | None = None,
    amount: Decimal | None = Query(default=None, gt=0),
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    if pool is None:
        raise HTTPException(503, GENERIC_ERROR_MESSAGE)
    try:
        account = await get_account(pool, account_id=account_id, user_id=user_id)
        if account is None:
            raise HTTPException(404, "Account not found")
        role = None
        if sub_ledger_id is not None:
            ledger = next((row for row in await list_sub_ledgers(pool, account_id=account_id)
                           if row["id"] == sub_ledger_id), None)
            if ledger is None:
                raise HTTPException(404, "Sub-ledger not found")
            role = ledger["role"]
        transaction = {
            "account_id": account_id, "account_type": account["account_type"], "currency": account["currency"],
            "txn_date": txn_date, "direction": direction, "sub_ledger_role": role, "amount": amount or Decimal("0"),
        }
        if kind is None:
            return {"items": [], "has_plan": await has_plan_for_transaction(pool, user_id=user_id, transaction=transaction)}
        items = await suggest_plan_entries(
            pool, user_id=user_id, transaction=transaction, kind=kind,
            category_id=category_id, loan_id=loan_id, amount=amount,
        )
        return {"items": items, "has_plan": bool(items)}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Could not suggest plan entries for a draft transaction")
        raise HTTPException(500, GENERIC_ERROR_MESSAGE) from None


class AllocationCreateItem(LoanLink):
    suggest_plan_entry: bool = False
    money_plan_entry_id: UUID | None = None
    money_plan_id: UUID | None = None
    kind: Literal["borrowed", "transfer"] | None = None
    category_id: UUID | None = None
    # Transfer-shaped split (ab-134) - exactly one of category_id or
    # transfer_reason_id may be set (both null is the existing reconciled-
    # no-category case). When transfer_reason_id is set, at most one of
    # the three source fields below may be meaningfully populated - a
    # source is one of a tracked account, a tracked sub-ledger, or a
    # free-text description, never several at once.
    transfer_reason_id: UUID | None = None
    source_account_id: UUID | None = None
    source_sub_ledger_id: UUID | None = None
    source_description: str | None = None
    amount: float
    note: str | None = None
    # ab-286: money in filed as a refund of this EXPENSE category.
    refund: bool = False


class CreateAllocationsResponse(TransactionDetailResponse):
    rule_remembered: bool


class CreateAllocationsRequest(BaseModel):
    allocations: list[AllocationCreateItem] = Field(min_length=1)
    # For statement rows, remember one category or one complete funds transfer.
    update_rule: bool = False


@dataclass
class _AllocationEffects:
    alerts: dict[tuple[UUID, date, str], Decimal] = field(default_factory=dict)
    remember: dict[UUID, RuleChoice] = field(default_factory=dict)


async def _write_allocations(pool, user_id, ids, operation, *args):
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(503, GENERIC_ERROR_MESSAGE)
    effects = _AllocationEffects()
    try:
        async with pool.acquire() as conn, conn.transaction():
            await lock_allocation_rows(conn, user_id=user_id, transaction_ids=ids)
            result = await operation(*args, user_id=user_id, pool=conn, effects=effects)
    except AllocationRejected as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Could not save allocations for user %s", user_id)
        raise HTTPException(500, GENERIC_ERROR_MESSAGE) from None

    # Notifications and payee learning remain best effort, after the writes commit.
    try:
        for (category, day, currency), amount in effects.alerts.items():
            await generate_budget_alerts(pool, user_id=user_id, category_id=category, txn_date=day,
                                         currency=currency, new_amount=amount)
    except Exception:
        logger.exception("Unexpected error generating budget alerts for user %s", user_id)
    try:
        await evaluate_plan_alerts(pool, user_id=user_id)
    except Exception:
        logger.exception("Could not evaluate Planner spending alerts for user %s", user_id)

    remembered = await _remember(pool, user_id=user_id, choice_by_transaction=effects.remember)
    return result, remembered


@router.post(
    "/{transaction_id}/allocations",
    response_model=CreateAllocationsResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_allocations_endpoint(
    transaction_id: UUID,
    body: CreateAllocationsRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    result, remembered = await _write_allocations(pool, user_id, [transaction_id], _create_allocations, transaction_id, body)
    return {**result, "rule_remembered": bool(remembered)}


async def _create_allocations(transaction_id, body, *, user_id, pool, effects):
    try:
        transaction = await get_transaction(pool, transaction_id=transaction_id, user_id=user_id)
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
        await _refuse_if_closed(pool, [transaction_id])

        for index, item in enumerate(body.allocations, start=1):
            if item.amount <= 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Split {index}: Amount must be greater than zero",
                )

        # ab-134: a transfer-shaped split (transfer_reason_id set) is an
        # alternative to a categorized one, never both - both null is
        # still the existing reconciled-no-category case. When it's
        # transfer-shaped, its source is exactly one of a tracked account,
        # a tracked sub-ledger, or a free-text description, never several.
        default_reason_id = None
        effective_source_descriptions: dict[int, str | None] = {}
        for index, item in enumerate(body.allocations, start=1):
            if item.kind == "transfer":
                if item.loan_role or item.loan_id or item.refund or item.category_id:
                    raise AllocationRejected(422, "A funds transfer cannot also be a loan, refund or category split.")
                if item.transfer_reason_id is None:
                    if default_reason_id is None:
                        default_reason_id = await get_or_create_transfer_reason(pool, user_id=user_id, name=BETWEEN_MY_ACCOUNTS)
                    item.transfer_reason_id = default_reason_id
            if item.category_id is not None and item.transfer_reason_id is not None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Split {index}: Can't set both a category and a transfer reason",
                )
            source_description = (item.source_description or "").strip() or None
            effective_source_descriptions[index] = source_description
            if item.transfer_reason_id is None:
                continue
            sources_given = sum(
                1
                for value in (item.source_account_id, item.source_sub_ledger_id, source_description)
                if value is not None
            )
            if sources_given > 1:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"Split {index}: A transfer's source is one of an account, a sub-ledger, "
                        "or a description - not several"
                    ),
                )

        for item in body.allocations:
            if item.kind == "borrowed":
                if transaction["direction"] != "in" or item.loan_role not in (None, "payout"):
                    raise AllocationRejected(422, "Borrowed applies only to incoming payouts.")
                if item.category_id or item.transfer_reason_id or item.refund or item.source_account_id or item.source_sub_ledger_id or item.source_description:
                    raise AllocationRejected(422, "Borrowed takes no category or transfer details.")
                item.loan_role = "payout"

        linked = [i for i in body.allocations if i.loan_id]
        loans = await owned_loans(pool, user_id, {i.loan_id for i in linked})
        if any(i.loan_role == "repayment" and i.category_id is None for i in linked):
            default_id = default_repayment_category(await get_user_categories(pool, user_id=user_id))
            for i in linked:
                if i.loan_role == "repayment" and i.category_id is None:
                    i.category_id = default_id
        category_ids = {item.category_id for item in body.allocations if item.category_id is not None}
        categories_by_id = {}
        if category_ids:
            found = await get_categories_by_ids(pool, category_ids=list(category_ids), user_id=user_id)
            categories_by_id = {category["id"]: category for category in found}
            missing = category_ids - categories_by_id.keys()
            if missing:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")

        for item in linked:
            validate_link(loans[item.loan_id], item.loan_role, transaction)
            validate_category(item.loan_role, categories_by_id.get(item.category_id), item.transfer_reason_id, item.refund)
            if item.source_account_id or item.source_sub_ledger_id or item.source_description:
                raise AllocationRejected(422, "A loan allocation takes no transfer source.")

        transfer_reason_ids = {
            item.transfer_reason_id for item in body.allocations if item.transfer_reason_id is not None
        }
        if transfer_reason_ids:
            found_reasons = await get_transfer_reasons_by_ids(
                pool, transfer_reason_ids=list(transfer_reason_ids), user_id=user_id
            )
            found_reason_ids = {reason["id"] for reason in found_reasons}
            missing_reasons = transfer_reason_ids - found_reason_ids
            if missing_reasons:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transfer reason not found")
            # ab-285: a money-in reason only on money in, and the other way.
            if any(reason.get("direction") not in (None, transaction["direction"]) for reason in found_reasons):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="That transfer reason is for money going the other way",
                )

        source_account_ids = {
            item.source_account_id for item in body.allocations if item.source_account_id is not None
        }
        if source_account_ids:
            found_accounts = await get_accounts_by_ids(
                pool, account_ids=list(source_account_ids), user_id=user_id
            )
            found_account_ids = {account["id"] for account in found_accounts}
            missing_accounts = source_account_ids - found_account_ids
            if missing_accounts:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source account not found")

        source_sub_ledger_ids = {
            item.source_sub_ledger_id for item in body.allocations if item.source_sub_ledger_id is not None
        }
        if source_sub_ledger_ids:
            found_sub_ledgers = await get_sub_ledgers_by_ids(
                pool, sub_ledger_ids=list(source_sub_ledger_ids), user_id=user_id
            )
            found_sub_ledger_ids = {sub_ledger["id"] for sub_ledger in found_sub_ledgers}
            missing_sub_ledgers = source_sub_ledger_ids - found_sub_ledger_ids
            if missing_sub_ledgers:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source sub-ledger not found")

        # ab-60: a category's type must match the transaction's direction -
        # skipped entirely for a null-category (reconciled, no category)
        # or transfer-shaped split, neither of which has a type to compare.
        expected_type = _CATEGORY_TYPE_FOR_DIRECTION[transaction["direction"]]
        for index, item in enumerate(body.allocations, start=1):
            if item.refund:
                # ab-286: a refund is money in, under an expense category,
                # and is never remembered.
                if transaction["direction"] != "in":
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"Split {index}: Only money in can be a refund",
                    )
                if item.category_id is None:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"Split {index}: A refund needs the expense category it comes off",
                    )
                if body.update_rule:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Refunds aren't remembered"
                    )
            if item.category_id is None:
                continue
            wanted = "expense" if item.refund else expected_type
            if categories_by_id[item.category_id]["type"] != wanted:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Split {index}: Category type doesn't match this transaction's direction",
                )

        plan_entry_ids = [item.money_plan_entry_id for item in body.allocations]
        plan_ids = [item.money_plan_id for item in body.allocations]
        for index, item in enumerate(body.allocations):
            if item.money_plan_id is not None:
                if item.money_plan_entry_id is not None:
                    raise AllocationRejected(422, "Choose either a plan or a plan entry.")
                await validate_open_plan_link(
                    pool, user_id=user_id, plan_id=item.money_plan_id, transactions=[transaction], category_id=item.category_id,
                )
            if item.money_plan_entry_id is not None:
                kind = split_link_kind(
                    transaction, category=categories_by_id.get(item.category_id), loan_role=item.loan_role,
                    transfer_reason_id=item.transfer_reason_id, refund=item.refund,
                )
                await validate_plan_entry_link(
                    pool, user_id=user_id, entry_id=item.money_plan_entry_id,
                    transactions=[transaction], kind=kind, loan_id=item.loan_id,
                )

            elif item.suggest_plan_entry and transaction.get("import_id") and item.category_id and not item.money_plan_id:
                kind = split_link_kind(
                    transaction, category=categories_by_id[item.category_id], loan_role=item.loan_role,
                    transfer_reason_id=item.transfer_reason_id, refund=item.refund,
                )
                matches = await suggest_plan_entries(
                    pool, user_id=user_id, transaction=transaction, kind=kind,
                    category_id=item.category_id, loan_id=item.loan_id, amount=Decimal(str(item.amount)),
                    prefer_shorter_window=True,
                )
                if matches:
                    plan_entry_ids[index] = matches[0]["id"]

        # ab-59: the sum of what's already allocated plus this request's
        # new splits can't exceed the transaction's own amount. Applies
        # identically to a transfer-shaped split's amount - it's the same
        # allocations row, just tagged with a reason instead of a category.
        existing_allocations = await get_allocations(pool, transaction_id=transaction_id)
        # asyncpg maps NUMERIC to Decimal - cast to float here since these
        # are compared/combined with Pydantic's plain float amounts below.
        already_allocated = sum(float(allocation["original_amount"]) for allocation in existing_allocations)
        new_total = sum(item.amount for item in body.allocations)
        transaction_amount = float(transaction["amount"])
        if already_allocated + new_total > transaction_amount:
            remaining = transaction_amount - already_allocated
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Amount can't exceed the remaining {remaining:.2f} {transaction['currency']}",
            )

        await insert_allocations(
            pool,
            transaction_id=transaction_id,
            category_ids=[item.category_id for item in body.allocations],
            transfer_reason_ids=[item.transfer_reason_id for item in body.allocations],
            source_account_ids=[item.source_account_id for item in body.allocations],
            source_sub_ledger_ids=[item.source_sub_ledger_id for item in body.allocations],
            source_descriptions=[
                effective_source_descriptions[index] for index in range(1, len(body.allocations) + 1)
            ],
            amounts=[item.amount for item in body.allocations],
            currency=transaction["currency"],
            notes=[item.note for item in body.allocations],
            **({"money_plan_entry_ids": plan_entry_ids} if any(plan_entry_ids) else {}),
            **({"money_plan_ids": plan_ids} if any(plan_ids) else {}),
            **({"loan_ids": [i.loan_id for i in body.allocations],
                "loan_roles": [i.loan_role for i in body.allocations]} if any(i.loan_role for i in body.allocations) else {}),
        )

        for item in body.allocations:
            if item.category_id is not None and not item.refund and not is_debt_ledger(transaction):
                key = (item.category_id, transaction["txn_date"], transaction["currency"])
                effects.alerts[key] = effects.alerts.get(key, Decimal(0)) + Decimal(str(item.amount))

        if body.update_rule and transaction.get("import_id") is not None:
            categories = {item.category_id for item in body.allocations}
            first = body.allocations[0]
            if (len(categories) == 1 and first.category_id is not None
                    and categories_by_id[first.category_id].get("entry_type") != "saving"):
                effects.remember[transaction_id] = first.category_id
            elif len(body.allocations) == 1 and first.transfer_reason_id and (
                first.source_account_id or first.source_sub_ledger_id or effective_source_descriptions[1]
            ):
                # Keep a free-text counterparty on the allocation only. Named
                # accounts and sub-ledgers are the destinations saved for reuse.
                effects.remember[transaction_id] = TransferPreference(
                    transfer_reason_id=first.transfer_reason_id,
                    source_account_id=first.source_account_id,
                    source_sub_ledger_id=first.source_sub_ledger_id,
                )

        transaction = await get_transaction(pool, transaction_id=transaction_id, user_id=user_id)
        allocations = await get_allocations(pool, transaction_id=transaction_id)
    except AllocationRejected as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Unexpected error creating allocations for transaction %s, user %s", transaction_id, user_id, exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return {**transaction, "allocations": allocations}


async def _remember(pool: asyncpg.Pool, *, user_id: UUID, choice_by_transaction: dict[UUID, RuleChoice]) -> int:
    """update_rule (ab-253): logged on failure, never fails the request -
    the allocations are already saved."""
    if not choice_by_transaction:
        return 0
    try:
        return await remember_preferred(
            pool,
            user_id=user_id,
            choice_by_transaction=choice_by_transaction,
            secret=get_settings().suggestion_key_secret,
        )
    except Exception:
        logger.error("Unexpected error remembering payee choices for user %s", user_id, exc_info=True)
        return 0


class EditAllocationResponse(TransactionDetailResponse):
    # The other sides of a transfer this row was paired with, now back in
    # their statement's review (the UI says so).
    released: list[UUID] = []
    created_categories: list[CreatedCategory] = []
    created_accounts: list[CreatedAccount] = []


@router.put("/{transaction_id}/allocation", response_model=EditAllocationResponse)
async def edit_allocation_endpoint(
    transaction_id: UUID,
    body: AllocationChoiceRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """ab-340: edit how a transaction is allocated, from anywhere - the same
    choice as one review group (type, category or transfer reason, the
    transfer's other side, note). Replaces every split; a transfer to one
    of the user's accounts pairs with that account's row. What the bank
    printed (date, amount, description) never changes."""
    check_choice(body)
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)

    try:
        if body.new_account is not None:
            await _validate_provider(pool, body.new_account.account_type, body.new_account.provider)
        async with pool.acquire() as conn:
            async with conn.transaction():
                result, released = await edit_allocation(
                    conn,
                    user_id=user_id,
                    transaction_id=transaction_id,
                    group=ApplyGroup(transaction_ids=[transaction_id], **body.model_dump()),
                    secret=get_settings().suggestion_key_secret,
                )
        transaction = await get_transaction(pool, transaction_id=transaction_id, user_id=user_id)
        allocations = await get_allocations(pool, transaction_id=transaction_id)
    except AllocationRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Unexpected error editing the allocation of transaction %s, user %s", transaction_id, user_id,
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None

    await alerts_after_apply(pool, user_id=user_id, result=result)
    return {
        **transaction,
        "allocations": allocations,
        "released": released,
        "created_categories": result.created_categories,
        "created_accounts": result.created_accounts,
    }


class UpdateAllocationRequest(LoanLink):
    money_plan_entry_id: UUID | None = None
    money_plan_id: UUID | None = None
    # Partial update - only the fields actually sent change (checked via
    # model_fields_set, so an explicit null category_id/note is a real
    # "clear it", distinct from leaving the field out).
    category_id: UUID | None = None
    amount: float | None = None
    note: str | None = None


@router.patch(
    "/{transaction_id}/allocations/{allocation_id}",
    response_model=TransactionDetailResponse,
)
async def update_allocation_endpoint(
    transaction_id: UUID,
    allocation_id: UUID,
    body: UpdateAllocationRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    result, _ = await _write_allocations(pool, user_id, [transaction_id], _update_allocation, transaction_id, allocation_id, body)
    return result


async def _update_allocation(transaction_id, allocation_id, body, *, user_id, pool, effects):
    try:
        transaction = await get_transaction(pool, transaction_id=transaction_id, user_id=user_id)
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")

        existing_allocations = await get_allocations(pool, transaction_id=transaction_id)
        current = next(
            (allocation for allocation in existing_allocations if str(allocation["id"]) == str(allocation_id)),
            None,
        )
        if current is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Allocation not found")

        sent = body.model_fields_set
        current_category_id = current["category_id"]
        current_amount = float(current["original_amount"])
        category_id = body.category_id if "category_id" in sent else current_category_id
        amount = body.amount if "amount" in sent and body.amount is not None else current_amount
        note = body.note if "note" in sent else current["note"]
        is_refund = bool(current.get("is_refund"))
        change_loan = "loan_id" in sent or "loan_role" in sent
        loan_id = body.loan_id if change_loan else current.get("loan_id")
        role = body.loan_role if change_loan else current.get("loan_role")
        if role == "payout" and category_id is not None:
            raise AllocationRejected(422, "A payout takes no income category.")
        if loan_id and (change_loan or "category_id" in sent):
            loan = (await owned_loans(pool, user_id, {loan_id}))[loan_id]
            validate_link(loan, role, transaction, retained=loan_id == current.get("loan_id"))
            if role == "repayment" and category_id is None:
                category_id = default_repayment_category(await get_user_categories(pool, user_id=user_id))
            category = None
            if category_id:
                found = await get_categories_by_ids(pool, category_ids=[category_id], user_id=user_id)
                if not found:
                    raise AllocationRejected(404, "Category not found")
                category = found[0]
            validate_category(role, category, current["transfer_reason_id"], is_refund)
        category_changed = str(category_id) != str(current_category_id)

        if amount <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Amount must be greater than zero",
            )

        # Same mutual exclusivity as create (ab-134) - a transfer-shaped
        # split can't also gain a category.
        if category_id is not None and current["transfer_reason_id"] is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Can't set both a category and a transfer reason",
            )

        if category_id is not None and category_changed:
            found = await get_categories_by_ids(pool, category_ids=[category_id], user_id=user_id)
            if not found:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
            # ab-286: a refund (money in under an expense category) can
            # move to another expense category, never to income. Turning a
            # split into a refund or back is remove-and-add, not an edit.
            if is_refund:
                if found[0]["type"] != "expense":
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="A refund stays under an expense category",
                    )
            # ab-60: category type must match the transaction's direction.
            elif found[0]["type"] != _CATEGORY_TYPE_FOR_DIRECTION[transaction["direction"]]:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Category type doesn't match this transaction's direction",
                )

        # ab-59: every OTHER split plus this one's new amount can't exceed
        # the transaction - this split's own current amount is left out,
        # or it would be counted twice.
        allocated_elsewhere = sum(
            float(allocation["original_amount"])
            for allocation in existing_allocations
            if str(allocation["id"]) != str(allocation_id)
        )
        transaction_amount = float(transaction["amount"])
        if allocated_elsewhere + amount > transaction_amount:
            remaining = transaction_amount - allocated_elsewhere
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Amount can't exceed the remaining {remaining:.2f} {transaction['currency']}",
            )

        change_plan_entry = "money_plan_entry_id" in sent
        money_plan_entry_id = body.money_plan_entry_id if change_plan_entry else current.get("money_plan_entry_id")
        change_plan = "money_plan_id" in sent
        money_plan_id = body.money_plan_id if change_plan else current.get("money_plan_id")
        if body.money_plan_id and body.money_plan_entry_id:
            raise AllocationRejected(422, "Choose either a plan or a plan entry.")
        if body.money_plan_id:
            change_plan_entry, money_plan_entry_id = True, None
        if body.money_plan_entry_id:
            change_plan, money_plan_id = True, None
        if money_plan_id is not None and (change_plan or category_changed):
            try:
                await validate_open_plan_link(
                    pool, user_id=user_id, plan_id=money_plan_id, transactions=[transaction], category_id=category_id,
                )
            except AllocationRejected:
                if change_plan:
                    raise
                change_plan, money_plan_id = True, None
        if money_plan_entry_id is not None and (change_plan_entry or category_changed or change_loan):
            category = None
            if category_id is not None:
                result = await get_categories_by_ids(pool, category_ids=[category_id], user_id=user_id)
                category = result[0] if result else None
            kind = split_link_kind(
                transaction, category=category, loan_role=role,
                transfer_reason_id=current["transfer_reason_id"], refund=is_refund,
            )
            try:
                await validate_plan_entry_link(
                    pool, user_id=user_id, entry_id=money_plan_entry_id, transactions=[transaction], kind=kind, loan_id=loan_id,
                )
            except AllocationRejected:
                if change_plan_entry:
                    raise
                # A changed allocation should not keep an incompatible former link.
                change_plan_entry, money_plan_entry_id = True, None

        await _refuse_if_closed(pool, [transaction_id])

        await update_allocation(
            pool,
            allocation_id=allocation_id,
            transaction_id=transaction_id,
            category_id=category_id,
            amount=amount,
            note=note,
            **({"change_plan_entry": True, "money_plan_entry_id": money_plan_entry_id} if change_plan_entry else {}),
            **({"change_plan": True, "money_plan_id": money_plan_id} if change_plan else {}),
            **({"change_loan": True, "loan_id": loan_id, "loan_role": role} if change_loan else {}),
        )

        if category_id is not None and not is_refund and not is_debt_ledger(transaction):
            added = Decimal(str(amount)) - (Decimal(0) if category_changed else Decimal(str(current_amount)))
            if added > 0:
                effects.alerts[category_id, transaction["txn_date"], transaction["currency"]] = added

        # Every category choice is remembered for the payee, latest wins
        # (2026-11-19): only when the category changed, the transaction
        # came from a statement (a manual entry has no payee), it isn't a
        # refund, and every split now shares this one category - a funds
        # transfer or a mixed split has no single answer to remember.
        others = [a for a in existing_allocations if str(a["id"]) != str(allocation_id)]
        if (
            category_changed
            and category_id is not None
            and not is_refund
            and found[0].get("entry_type") != "saving"
            and transaction.get("import_id") is not None
            and all(
                a["transfer_reason_id"] is None and str(a["category_id"]) == str(category_id) for a in others
            )
        ):
            effects.remember[transaction_id] = category_id

        transaction = await get_transaction(pool, transaction_id=transaction_id, user_id=user_id)
        allocations = await get_allocations(pool, transaction_id=transaction_id)
    except AllocationRejected as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Unexpected error updating allocation %s for transaction %s, user %s",
            allocation_id,
            transaction_id,
            user_id,
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return {**transaction, "allocations": allocations}


@router.delete(
    "/{transaction_id}/allocations/{allocation_id}",
    response_model=TransactionDetailResponse,
)
async def delete_allocation_endpoint(
    transaction_id: UUID,
    allocation_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    try:
        transaction = await get_transaction(pool, transaction_id=transaction_id, user_id=user_id)
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")

        await _refuse_if_closed(pool, [transaction_id])

        deleted = await delete_allocation(pool, allocation_id=allocation_id, transaction_id=transaction_id)
        if not deleted:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Allocation not found")

        transaction = await get_transaction(pool, transaction_id=transaction_id, user_id=user_id)
        allocations = await get_allocations(pool, transaction_id=transaction_id)
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Unexpected error deleting allocation %s for transaction %s, user %s",
            allocation_id,
            transaction_id,
            user_id,
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return {**transaction, "allocations": allocations}


@router.delete("/{transaction_id}/allocations", response_model=TransactionDetailResponse)
async def clear_allocations_endpoint(
    transaction_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE
        )

    try:
        transaction = await get_transaction(pool, transaction_id=transaction_id, user_id=user_id)
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")

        await _refuse_if_closed(pool, [transaction_id])

        await delete_allocations_for_transaction(pool, transaction_id=transaction_id)

        transaction = await get_transaction(pool, transaction_id=transaction_id, user_id=user_id)
        allocations = await get_allocations(pool, transaction_id=transaction_id)
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Unexpected error clearing allocations for transaction %s, user %s",
            transaction_id,
            user_id,
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return {**transaction, "allocations": allocations}


class BulkAllocationMapping(LoanLink):
    transaction_id: UUID
    category_id: UUID | None = None


class BulkAllocateRequest(LoanLink):
    # Exactly one shape: uniform (transaction_ids [+ category_id]) or
    # per-transaction mapping (allocations) - validated in the handler
    # below, not here, matching this file's existing convention of
    # business-rule checks living in the route rather than the model
    # (see CreateTransactionsRequest's own sibling fields).
    transaction_ids: list[UUID] | None = None
    category_id: UUID | None = None
    allocations: list[BulkAllocationMapping] | None = None
    # ab-253 "use this from now on" for every row given a category.
    update_rule: bool = False


class BulkAllocateResponse(BaseModel):
    remembered_count: int
    updated: list[UUID]
    skipped: list[UUID]


@router.post("/bulk-allocate", response_model=BulkAllocateResponse, status_code=status.HTTP_201_CREATED)
async def bulk_allocate_endpoint(
    body: BulkAllocateRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    ids = body.transaction_ids or [item.transaction_id for item in body.allocations or []]
    result, remembered = await _write_allocations(pool, user_id, ids, _bulk_allocate, body)
    return {**result, "remembered_count": remembered}


async def _bulk_allocate(body, *, user_id, pool, effects):
    uniform_shape = body.transaction_ids is not None
    mapping_shape = body.allocations is not None
    if uniform_shape == mapping_shape:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide exactly one of transaction_ids or allocations",
        )
    if uniform_shape and not body.transaction_ids:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="transaction_ids can't be empty")
    if mapping_shape and not body.allocations:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="allocations can't be empty")

    if mapping_shape and body.loan_id:
        raise HTTPException(422, "Set loan links on each row when using per-transaction allocations.")
    if mapping_shape and len({i.transaction_id for i in body.allocations}) != len(body.allocations):
        raise HTTPException(422, "A transaction appears more than once.")
    # Resolve each transaction's category_id up front, independent of shape.
    category_by_transaction: dict[UUID, UUID | None] = (
        {transaction_id: body.category_id for transaction_id in body.transaction_ids}
        if uniform_shape
        else {item.transaction_id: item.category_id for item in body.allocations}
    )

    try:
        transactions = await get_transactions_with_allocated(
            pool, transaction_ids=list(category_by_transaction.keys()), user_id=user_id
        )
        transactions_by_id = {transaction["id"]: transaction for transaction in transactions}
        if category_by_transaction.keys() - transactions_by_id.keys():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
        # ab-169: all or nothing - one row in a closed period refuses the lot.
        await _refuse_if_closed(pool, list(category_by_transaction))

        links = ({tid: body for tid in body.transaction_ids if body.loan_id} if uniform_shape else
                 {i.transaction_id: i for i in body.allocations if i.loan_id})
        loans = await owned_loans(pool, user_id, {i.loan_id for i in links.values()})
        if any(i.loan_role == "repayment" and i.category_id is None for i in links.values()):
            default_id = default_repayment_category(await get_user_categories(pool, user_id=user_id))
            for tid, link in links.items():
                if link.loan_role == "repayment" and link.category_id is None:
                    category_by_transaction[tid] = default_id
        category_ids = {cid for cid in category_by_transaction.values() if cid is not None}
        categories_by_id = {}
        if category_ids:
            found = await get_categories_by_ids(pool, category_ids=list(category_ids), user_id=user_id)
            categories_by_id = {category["id"]: category for category in found}

        for tid, link in links.items():
            validate_link(loans[link.loan_id], link.loan_role, transactions_by_id[tid])
            validate_category(link.loan_role, categories_by_id.get(category_by_transaction[tid]))

        # Checks (ab-60 type vs direction) and amounts (ab-59 remaining
        # balance only) are shared with the statement confirm step (ab-253).
        try:
            plan = plan_bulk_allocation(
                category_by_transaction, transactions_by_id=transactions_by_id, categories_by_id=categories_by_id
            )
        except AllocationRejected as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None

        if plan.transaction_ids:
            await insert_bulk_allocations(
                pool,
                transaction_ids=plan.transaction_ids,
                category_ids=plan.category_ids,
                amounts=plan.amounts,
                currencies=plan.currencies,
                **({"loan_ids": [links[t].loan_id if t in links else None for t in plan.transaction_ids],
                    "loan_roles": [links[t].loan_role if t in links else None for t in plan.transaction_ids]} if links else {}),
            )

            effects.alerts.update(alert_groups(plan, transactions_by_id))
    except AllocationRejected as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error bulk-allocating for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    if body.update_rule:
        for tid, cid in zip(plan.transaction_ids, plan.category_ids):
            if cid and transactions_by_id[tid].get("import_id") and categories_by_id[cid].get("entry_type") != "saving":
                effects.remember[tid] = cid

    return {"updated": plan.updated, "skipped": plan.skipped}


class TransactionCreateItem(BaseModel):
    client_id: UUID | None = None
    account_id: UUID
    sub_ledger_id: UUID | None = None
    txn_date: date
    # Validated manually against ("in", "out") below rather than typed as
    # Literal - every business-rule failure in this batch (this included)
    # reports as the same "Row N: ..." string, matching ManualEntryTable's
    # (ab-45/ab-46) own client-side messages, rather than mixing that with
    # Pydantic's structured per-field error shape for some checks only.
    direction: str
    amount: float
    description: str | None = None


class CreateTransactionsRequest(BaseModel):
    repayment_for_loan_id: UUID | None = None
    existing_repayment_ids: list[UUID] = Field(default_factory=list, max_length=5000)
    transactions: list[TransactionCreateItem] = Field(min_length=1)


class CreateTransactionsResponse(BaseModel):
    items: list[TransactionListItem]


@router.post("/batch", response_model=CreateTransactionsResponse, status_code=status.HTTP_201_CREATED)
async def create_transactions_endpoint(
    body: CreateTransactionsRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)

    try:
        accounts_by_id: dict[UUID, dict] = {}
        sub_ledgers_by_account: dict[UUID, list[dict]] = {}

        for index, item in enumerate(body.transactions, start=1):
            row_label = f"Row {index}"

            if item.account_id not in accounts_by_id:
                account = await get_account(pool, account_id=item.account_id, user_id=user_id)
                if account is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND, detail=f"{row_label}: Account not found"
                    )
                accounts_by_id[item.account_id] = account
                sub_ledgers_by_account[item.account_id] = await list_sub_ledgers(
                    pool, account_id=item.account_id
                )

            sub_ledgers = sub_ledgers_by_account[item.account_id]
            if sub_ledgers:
                if item.sub_ledger_id is None:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"{row_label}: Sub-ledger is required",
                    )
                if not any(sl["id"] == item.sub_ledger_id for sl in sub_ledgers):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"{row_label}: Sub-ledger does not belong to this account",
                    )
            elif item.sub_ledger_id is not None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"{row_label}: This account has no sub-ledgers",
                )

            if item.txn_date > date.today():
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"{row_label}: Date cannot be in the future",
                )
            if item.direction not in ("in", "out"):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"{row_label}: Direction must be 'in' or 'out'",
                )
            if item.amount <= 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"{row_label}: Amount must be greater than zero",
                )

        # ab-169: a manual row can't be added into a closed period.
        for account_id in accounts_by_id:
            dates = [item.txn_date for item in body.transactions if item.account_id == account_id]
            if await closed_periods_repo.closed_dates(pool, account_id=account_id, dates=dates):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=CLOSED_PERIOD)

        manual_rows = dict(
            account_ids=[item.account_id for item in body.transactions],
            sub_ledger_ids=[item.sub_ledger_id for item in body.transactions],
            txn_dates=[item.txn_date for item in body.transactions],
            amounts=[item.amount for item in body.transactions],
            currencies=[accounts_by_id[item.account_id]["currency"] for item in body.transactions],
            directions=[item.direction for item in body.transactions],
            descriptions=[item.description for item in body.transactions],
        )
        if body.repayment_for_loan_id is not None:
            async with pool.acquire() as conn, conn.transaction():
                try:
                    created = await insert_manual_transactions(
                        conn, **manual_rows, client_ids=[item.client_id for item in body.transactions],
                    )
                except asyncpg.UniqueViolationError:
                    raise HTTPException(409, "A repayment was already submitted. Check the loan activity.") from None
                ids = [*body.existing_repayment_ids, *(row["id"] for row in created)]
                result = await apply_groups(
                    conn, user_id=user_id, secret=get_settings().suggestion_key_secret,
                    groups=[ApplyGroup(transaction_ids=[tid], kind="loan_repayment", per_line=True,
                                       loan_id=body.repayment_for_loan_id, loan_role="repayment") for tid in ids],
                )
            await alerts_after_apply(pool, user_id=user_id, result=result)
        else:
            if body.existing_repayment_ids:
                raise HTTPException(422, "Choose the loan for these repayments.")
            created = await insert_manual_transactions(pool, **manual_rows)
    except AllocationRejected as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error creating manual transactions for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    sub_ledger_names = {
        sub_ledger["id"]: sub_ledger["name"]
        for sub_ledgers in sub_ledgers_by_account.values()
        for sub_ledger in sub_ledgers
    }
    items = [
        {
            **row,
            "sub_ledger_name": sub_ledger_names.get(row["sub_ledger_id"]),
            "status": "reconciled" if body.repayment_for_loan_id else "unreconciled",
        }
        for row in created
    ]
    return {"items": items}


# --- rows handled at import (ab-281) ------------------------------------------


class UndoHandlingResponse(BaseModel):
    # The row itself, plus a transfer's other leg when it goes back too.
    returned_to_review: list[UUID]


class HandledCategoryRequest(LoanLink):
    money_plan_entry_id: UUID | None = None
    category_id: UUID


class HandledCategoryResponse(BaseModel):
    money_plan_entry_id: UUID | None = None
    transaction_id: UUID
    category_id: UUID
    category_name: str


async def _run_handling_correction(pool: asyncpg.Pool | None, action, *, transaction_id: UUID, user_id: UUID):
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                return await action(conn)
    except (HandlingRejected, AllocationRejected) as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    except Exception:
        logger.error(
            "Unexpected error correcting handled row %s, user %s", transaction_id, user_id, exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None


@router.delete("/{transaction_id}/handling", response_model=UndoHandlingResponse)
async def undo_handling_endpoint(
    transaction_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """"Not a charge / loan / transfer": undoes what the import did with
    this row and returns it to the review for good. Unpairs a transfer."""
    secret = get_settings().suggestion_key_secret
    back = await _run_handling_correction(
        pool,
        lambda conn: undo_handling(conn, transaction_id=transaction_id, user_id=user_id, secret=secret),
        transaction_id=transaction_id,
        user_id=user_id,
    )
    return {"returned_to_review": back}


@router.put("/{transaction_id}/handling/category", response_model=HandledCategoryResponse)
async def change_handled_category_endpoint(
    transaction_id: UUID,
    body: HandledCategoryRequest,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """Files a handled charge (or loan row) under another of the user's
    categories. An explicitly linked repayment teaches the user's private rule."""
    return await _run_handling_correction(
        pool,
        lambda conn: change_handled_category(
            conn, transaction_id=transaction_id, user_id=user_id, category_id=body.category_id,
            **({"loan_id": body.loan_id, "loan_role": body.loan_role, "change_loan": True,
                 "secret": get_settings().suggestion_key_secret}
               if {"loan_id","loan_role"} & body.model_fields_set else {}),
            **({"money_plan_entry_id": body.money_plan_entry_id, "change_plan_entry": True}
               if "money_plan_entry_id" in body.model_fields_set else {}),
        ),
        transaction_id=transaction_id,
        user_id=user_id,
    )


class DeleteTransactionResponse(BaseModel):
    # The other sides of a transfer this row was paired with, now back in
    # their statement's review (the UI says so).
    released: list[UUID] = []


@router.delete("/{transaction_id}", response_model=DeleteTransactionResponse)
async def delete_transaction_endpoint(
    transaction_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    """ab-342: delete a manual entry (soft). A statement row is refused (409)."""
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                released = await delete_manual_transaction(
                    conn, user_id=user_id, transaction_id=transaction_id,
                    secret=get_settings().suggestion_key_secret,
                )
    except AllocationRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    except Exception:
        logger.error("Unexpected error deleting transaction %s, user %s", transaction_id, user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None
    return {"released": released}


@router.post("/{transaction_id}/restore", status_code=status.HTTP_204_NO_CONTENT)
async def restore_transaction_endpoint(
    transaction_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> None:
    """ab-342: Undo a delete (the toast's Undo)."""
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await restore_manual_transaction(conn, user_id=user_id, transaction_id=transaction_id)
    except AllocationRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    except Exception:
        logger.error("Unexpected error restoring transaction %s, user %s", transaction_id, user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=GENERIC_ERROR_MESSAGE
        ) from None
