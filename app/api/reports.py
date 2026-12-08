import csv
import io
import logging
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID
from xml.sax.saxutils import escape

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field

from app.core.db import get_pool
from app.core.errors import GENERIC_ERROR_MESSAGE
from app.core.security import get_current_user_id
from app.repositories.accounts import get_account
from app.repositories.money_plans import get_money_plan
from app.repositories.reports import (
    ReportFilters,
    build_report,
    complete_category_breakdown,
    fetch_report_rows,
    get_account_summary,
    get_budget_plans_report,
    get_category_summary,
    get_report,
    get_report_csv_rows,
    get_transaction_statement,
    funds_transfer_totals,
    get_transfers,
    resolve_report_currency,
)
from app.services.plan_actual_report import REPORT_COLUMNS, build_plan_actual_report, plan_actual_export_rows
from app.services.report_pdf import build_report_pdf, build_simple_table_pdf

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/reports", tags=["reports"])

# Matches transactions.py's list endpoint convention: the ticket wording
# calls this filter "type", but this codebase's established name
# everywhere else is "direction" - kept consistent here rather than
# introducing a second name for the same thing.
Direction = Literal["in", "out"]

# Category Summary export (ab-152) is shared by the Expenses and Income
# report views - categories.type's own column values, reused here rather
# than inventing a second "expense"/"income" vocabulary.
CategoryType = Literal["expense", "income"]

# Transaction Statement's own status filter (2026-10-02) - deliberately
# 2-state (not Transactions list's reconciled/partial/unreconciled),
# matching the Accounts list page's own reconciled/unreconciled filter:
# "partial" folds into "unreconciled" at this level.
TransactionStatementStatus = Literal["reconciled", "unreconciled"]


async def _build_filters(
    pool: asyncpg.Pool,
    *,
    user_id: UUID,
    account_id: UUID | None,
    from_date: date | None,
    to_date: date | None,
    direction: str | None,
    currency: str | None,
) -> tuple[ReportFilters, dict | None]:
    """Shared by all three /reports endpoints (ab-82/83/84/85/127) so the
    exact same filter set backs the JSON report, the CSV export, and the
    PDF export - a 404 on a bad account_id and the default_currency
    fallback only ever need writing once. Returns the resolved account
    row too (None if account_id wasn't given), for the PDF export's own
    filter-summary line.
    """
    account = None
    if account_id is not None:
        account = await get_account(pool, account_id=account_id, user_id=user_id)
        if account is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

    resolved_currency = await resolve_report_currency(pool, user_id=user_id, currency=currency)
    filters = ReportFilters(
        user_id=user_id,
        currency=resolved_currency,
        account_id=account_id,
        from_date=from_date,
        to_date=to_date,
        direction=direction,
    )
    return filters, account


class CategoryBreakdownItem(BaseModel):
    category_id: UUID
    category_name: str | None
    category_type: str | None
    entry_type: str = "general"
    total: Decimal


class ReportResponse(BaseModel):
    currency: str
    total_in: Decimal
    total_out: Decimal
    # ab-259: net money into savings - neither income nor spending.
    total_saving: Decimal = Decimal("0.00")
    net: Decimal
    by_category: list[CategoryBreakdownItem]
    reconciled_no_category_total: Decimal
    unreconciled_total: Decimal


class AccountSummaryItem(BaseModel):
    account_id: UUID
    account_nickname: str
    money_in: Decimal
    money_out: Decimal
    saving: Decimal = Decimal("0.00")


class AccountSummaryResponse(BaseModel):
    items: list[AccountSummaryItem]


class TransferItem(BaseModel):
    """One funds transfer (ab-291): From -> To by direction."""
    id: UUID
    # ab-340: the transaction to edit ("Add account" on a "—" side).
    transaction_id: UUID
    date: date
    from_label: str
    from_account_id: UUID | None
    to_label: str
    to_account_id: UUID | None
    reason: str | None
    amount: Decimal
    currency: str


class TransferTotal(BaseModel):
    account_id: UUID
    account_name: str
    currency: str
    sent: Decimal
    received: Decimal


class TransferListResponse(BaseModel):
    items: list[TransferItem]
    totals: list[TransferTotal]


class TransactionStatementRow(BaseModel):
    id: UUID
    description: str
    date: date
    balance: Decimal | None
    credit: Decimal | None
    debit: Decimal | None
    status: str
    reconciled_category: str | None
    category_names: list[str] = Field(default_factory=list)
    transfer_names: list[str] = Field(default_factory=list)
    has_no_category: bool = False
    partly_allocated: bool = False


class TransactionStatementResponse(BaseModel):
    opening_balance: Decimal | None
    rows: list[TransactionStatementRow]
    # Every row matching the filters, regardless of page/page_size - lets
    # a paginated caller (the Account Statement drawer) know when it's
    # loaded everything. Equals len(rows) for an unpaginated call (the
    # Transaction Statement report and its CSV/PDF export).
    total: int
    total_credit: Decimal
    total_debit: Decimal
    closing_balance: Decimal | None


def _require_pool(pool: asyncpg.Pool | None) -> None:
    if pool is None:
        logger.error("Database pool unavailable")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=GENERIC_ERROR_MESSAGE)


def _csv_response(column_headers: list[str], rows: list[list], *, filename: str) -> Response:
    """Shared CSV-writing boilerplate for every ab-152 export - same
    csv.writer/io.StringIO pattern as export_report_csv_endpoint (ab-84)
    below, just parameterized by headers/rows/filename so the four new
    export types don't each reimplement it.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(column_headers)
    for row in rows:
        writer.writerow(row)
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _pdf_response(pdf_bytes: bytes, *, filename: str) -> Response:
    """Shared PDF Response-wrapping boilerplate, mirroring
    export_report_pdf_endpoint's own Content-Disposition/media_type
    convention (ab-85) for the four new ab-152 export types."""
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("", response_model=ReportResponse)
async def get_report_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    account_id: UUID | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    direction: Direction | None = None,
    currency: str | None = Query(default=None),
    category_type: CategoryType | None = None,
) -> dict:
    _require_pool(pool)

    try:
        filters, _account = await _build_filters(
            pool,
            user_id=user_id,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
            direction=direction,
            currency=currency,
        )
        report = await get_report(pool, filters)
        if category_type is not None:
            report["by_category"] = await complete_category_breakdown(
                pool, user_id=user_id, category_type=category_type, breakdown=report["by_category"],
            )
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error building report for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return report


@router.get("/export.csv")
async def export_report_csv_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    account_id: UUID | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    direction: Direction | None = None,
    currency: str | None = Query(default=None),
) -> Response:
    _require_pool(pool)

    try:
        filters, _account = await _build_filters(
            pool,
            user_id=user_id,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
            direction=direction,
            currency=currency,
        )
        csv_rows = await get_report_csv_rows(pool, filters)
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting report CSV for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        ["Date", "Account", "Direction", "Amount", "Currency", "Categories", "Counterparty", "Description"]
    )
    for row in csv_rows:
        writer.writerow(
            [
                row["txn_date"],
                row["account_nickname"],
                row["direction"],
                row["amount"],
                row["currency"],
                row["categories"],
                row["counterparty"],
                row["description"],
            ]
        )

    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="report.csv"'},
    )


@router.get("/export.pdf")
async def export_report_pdf_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    account_id: UUID | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    direction: Direction | None = None,
    currency: str | None = Query(default=None),
) -> Response:
    _require_pool(pool)

    try:
        filters, account = await _build_filters(
            pool,
            user_id=user_id,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
            direction=direction,
            currency=currency,
        )
        rows = await fetch_report_rows(pool, filters)
        report = build_report(rows, currency=filters.currency)
        pdf_bytes = build_report_pdf(
            report,
            account_name=account["nickname"] if account else None,
            from_date=from_date,
            to_date=to_date,
            direction=direction,
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting report PDF for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="report.pdf"'},
    )


@router.get("/accounts", response_model=AccountSummaryResponse)
async def get_account_summary_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    account_id: UUID | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
) -> dict:
    """Account Summary (ab-150) - every account the user has, or just the
    one matching account_id, with optional transaction date bounds."""
    _require_pool(pool)

    try:
        items = await get_account_summary(
            pool, user_id=user_id, account_id=account_id, from_date=from_date, to_date=to_date,
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error building account summary for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return {"items": items}


@router.get("/transfers", response_model=TransferListResponse)
async def get_transfers_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    account_id: UUID | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
) -> dict:
    """Funds transfers (ab-150, ab-291) - one row per transfer matching the
    filters, newest first, plus totals sent/received per account (see
    get_transfers' own docstring)."""
    _require_pool(pool)

    try:
        items = await get_transfers(
            pool,
            user_id=user_id,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error building transfer list for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return {"items": items, "totals": funds_transfer_totals(items)}


# --- Account Summary export (ab-152) ------------------------------------


@router.get("/accounts/export.csv")
async def export_account_summary_csv_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    account_id: UUID | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
) -> Response:
    _require_pool(pool)

    try:
        items = await get_account_summary(
            pool, user_id=user_id, account_id=account_id, from_date=from_date, to_date=to_date,
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting account summary CSV for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    rows = [[item["account_nickname"], item["money_in"], item["money_out"]] for item in items]
    return _csv_response(["Account", "Money In", "Money Out"], rows, filename="account-summary.csv")


@router.get("/accounts/export.pdf")
async def export_account_summary_pdf_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    account_id: UUID | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
) -> Response:
    _require_pool(pool)

    try:
        items = await get_account_summary(
            pool, user_id=user_id, account_id=account_id, from_date=from_date, to_date=to_date,
        )
        account_name = None
        if account_id is not None:
            account = await get_account(pool, account_id=account_id, user_id=user_id)
            account_name = account["nickname"] if account else None
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting account summary PDF for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    rows = [[item["account_nickname"], str(item["money_in"]), str(item["money_out"])] for item in items]
    pdf_bytes = build_simple_table_pdf(
        "Account Summary", ["Account", "Money In", "Money Out"], rows,
        account_name=account_name, from_date=from_date, to_date=to_date,
    )
    return _pdf_response(pdf_bytes, filename="account-summary.pdf")


# --- Budget Plans Summary -----------------------------------------------

_BUDGET_PLAN_COLUMNS = ["Window", "Planned Money In", "Planned Money Out", "Actual Money In", "Actual Money Out"]


class BudgetPlanSummaryRow(BaseModel):
    id: UUID
    first_day: date
    last_day: date
    currency: str
    planned_money_in: Decimal
    planned_money_out: Decimal
    actual_money_in: Decimal
    actual_money_out: Decimal


@router.get("/budget-plans", response_model=list[BudgetPlanSummaryRow])
async def get_budget_plans_summary_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
) -> list[dict]:
    _require_pool(pool)
    try:
        return await get_budget_plans_report(pool, user_id=user_id, from_date=from_date, to_date=to_date)
    except Exception:
        logger.exception("Unexpected error reading budget plans summary for user %s", user_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None


def _budget_plans_export_rows(plans: list[dict]) -> list[list[str]]:
    return [
        [
            f"{plan['first_day']} - {plan['last_day']}",
            str(plan["planned_money_in"]),
            str(plan["planned_money_out"]),
            str(plan["actual_money_in"]),
            str(plan["actual_money_out"]),
        ]
        for plan in plans
    ]


@router.get("/budget-plans/export.csv")
async def export_budget_plans_csv_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
) -> Response:
    _require_pool(pool)

    try:
        plans = await get_budget_plans_report(pool, user_id=user_id, from_date=from_date, to_date=to_date)
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting budget plans CSV for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return _csv_response(_BUDGET_PLAN_COLUMNS, _budget_plans_export_rows(plans), filename="budget-plans.csv")


@router.get("/budget-plans/export.pdf")
async def export_budget_plans_pdf_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
) -> Response:
    _require_pool(pool)

    try:
        plans = await get_budget_plans_report(pool, user_id=user_id, from_date=from_date, to_date=to_date)
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting budget plans PDF for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    pdf_bytes = build_simple_table_pdf(
        "Budget Plans Summary", _BUDGET_PLAN_COLUMNS, _budget_plans_export_rows(plans),
        from_date=from_date, to_date=to_date,
    )
    return _pdf_response(pdf_bytes, filename="budget-plans.pdf")


# --- Category Summary export (ab-152, shared by Expenses/Income) --------


@router.get("/categories/export.csv")
async def export_category_summary_csv_endpoint(
    category_type: CategoryType,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
) -> Response:
    _require_pool(pool)

    try:
        filters, _account = await _build_filters(
            pool,
            user_id=user_id,
            account_id=None,
            from_date=from_date,
            to_date=to_date,
            direction=None,
            currency=None,
        )
        items = await get_category_summary(pool, filters, category_type=category_type)
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting category summary CSV for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    rows = [[item["category_name"] or "—", item["total"]] for item in items]
    return _csv_response(
        ["Category", "Amount"],
        rows,
        filename=f"{category_type}-summary.csv",
    )


@router.get("/categories/export.pdf")
async def export_category_summary_pdf_endpoint(
    category_type: CategoryType,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
) -> Response:
    _require_pool(pool)

    try:
        filters, _account = await _build_filters(
            pool,
            user_id=user_id,
            account_id=None,
            from_date=from_date,
            to_date=to_date,
            direction=None,
            currency=None,
        )
        items = await get_category_summary(pool, filters, category_type=category_type)
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting category summary PDF for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    rows = [[item["category_name"] or "—", str(item["total"])] for item in items]
    title = "Expense Summary" if category_type == "expense" else "Income Summary"
    pdf_bytes = build_simple_table_pdf(
        title, ["Category", "Amount"], rows, from_date=from_date, to_date=to_date
    )
    return _pdf_response(pdf_bytes, filename=f"{category_type}-summary.pdf")


# --- Funds transfers export (ab-152, ab-291) -------------------------------

TRANSFER_COLUMNS = ["Date", "From", "To", "Reason", "Amount", "Currency"]


@router.get("/transfers/export.csv")
async def export_transfers_csv_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    account_id: UUID | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
) -> Response:
    _require_pool(pool)

    try:
        items = await get_transfers(
            pool,
            user_id=user_id,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting transfers CSV for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    rows = [
        [item["date"], item["from_label"], item["to_label"], item["reason"] or "—", item["amount"], item["currency"]]
        for item in items
    ]
    return _csv_response(TRANSFER_COLUMNS, rows, filename="funds-transfers.csv")


@router.get("/transfers/export.pdf")
async def export_transfers_pdf_endpoint(
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    account_id: UUID | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
) -> Response:
    _require_pool(pool)

    try:
        items = await get_transfers(
            pool,
            user_id=user_id,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
        )
        account_name = None
        if account_id is not None:
            account = await get_account(pool, account_id=account_id, user_id=user_id)
            account_name = account["nickname"] if account else None
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting transfers PDF for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    rows = [
        [str(item["date"]), item["from_label"], item["to_label"], item["reason"] or "—", str(item["amount"]),
         item["currency"]]
        for item in items
    ]
    pdf_bytes = build_simple_table_pdf(
        "Funds transfers",
        TRANSFER_COLUMNS,
        rows,
        account_name=account_name,
        from_date=from_date,
        to_date=to_date,
    )
    return _pdf_response(pdf_bytes, filename="funds-transfers.pdf")


# --- Transaction Statement (2026-10-02) -----------------------------------


def _format_statement_amount(value: Decimal | None) -> str:
    return "" if value is None else str(value)


def _format_statement_balance(value: Decimal | None) -> str:
    return "—" if value is None else str(value)


def _statement_table_rows(statement: dict) -> list[list[str]]:
    """Shared by the CSV/PDF exports (and not the JSON endpoint, which
    returns opening_balance/closing_balance/totals as their own fields
    for the frontend to style distinctly) - flattens the statement into
    plain table rows: a leading "Balance b/f" row when an opening balance
    is known, one row per transaction, and a trailing "Total" row. Date
    and Reconciled Category (2026-10-02 feedback) are each their own
    column - both blank for the b/f/Total rows, which aren't tied to one
    transaction.
    """
    rows = []
    if statement["opening_balance"] is not None:
        rows.append(["Balance b/f", "", "", _format_statement_balance(statement["opening_balance"]), "", ""])
    for row in statement["rows"]:
        rows.append(
            [
                row["description"],
                row["reconciled_category"] or "",
                str(row["date"]),
                _format_statement_balance(row["balance"]),
                _format_statement_amount(row["credit"]),
                _format_statement_amount(row["debit"]),
            ]
        )
    rows.append(
        [
            "Total",
            "",
            "",
            _format_statement_balance(statement["closing_balance"]),
            _format_statement_amount(statement["total_credit"]),
            _format_statement_amount(statement["total_debit"]),
        ]
    )
    return rows


async def _resolve_statement_account(
    pool: asyncpg.Pool, *, account_id: UUID, user_id: UUID
) -> dict:
    account = await get_account(pool, account_id=account_id, user_id=user_id)
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return account


@router.get("/transaction-statement", response_model=TransactionStatementResponse)
async def get_transaction_statement_endpoint(
    account_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    txn_status: TransactionStatementStatus | None = Query(default=None, alias="status"),
    category_id: UUID | None = Query(default=None),
    # Optional, both or neither - the Account Statement drawer lazy-loads
    # a page at a time; the Transaction Statement report itself (and its
    # CSV/PDF export, which call get_transaction_statement directly, not
    # through this endpoint) omit them and get every row.
    page: int | None = Query(default=None, ge=1),
    page_size: int | None = Query(default=None, ge=1, le=100),
) -> dict:
    """account_id is required (unlike every other /reports filter) - a
    running balance is inherently a single-account concept, so there's no
    "all accounts" view of this report."""
    _require_pool(pool)

    try:
        await _resolve_statement_account(pool, account_id=account_id, user_id=user_id)
        statement = await get_transaction_statement(
            pool,
            user_id=user_id,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
            status_filter=txn_status,
            category_id=category_id,
            page=page,
            page_size=page_size,
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error building transaction statement for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return statement


@router.get("/transaction-statement/export.csv")
async def export_transaction_statement_csv_endpoint(
    account_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    txn_status: TransactionStatementStatus | None = Query(default=None, alias="status"),
    category_id: UUID | None = Query(default=None),
) -> Response:
    _require_pool(pool)

    try:
        await _resolve_statement_account(pool, account_id=account_id, user_id=user_id)
        statement = await get_transaction_statement(
            pool,
            user_id=user_id,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
            status_filter=txn_status,
            category_id=category_id,
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting transaction statement CSV for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    return _csv_response(
        ["Description", "Reconciled Category", "Date", "Balance", "Credit", "Debit"],
        _statement_table_rows(statement),
        filename="transaction-statement.csv",
    )


@router.get("/transaction-statement/export.pdf")
async def export_transaction_statement_pdf_endpoint(
    account_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    txn_status: TransactionStatementStatus | None = Query(default=None, alias="status"),
    category_id: UUID | None = Query(default=None),
) -> Response:
    _require_pool(pool)

    try:
        account = await _resolve_statement_account(pool, account_id=account_id, user_id=user_id)
        statement = await get_transaction_statement(
            pool,
            user_id=user_id,
            account_id=account_id,
            from_date=from_date,
            to_date=to_date,
            status_filter=txn_status,
            category_id=category_id,
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Unexpected error exporting transaction statement PDF for user %s", user_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=GENERIC_ERROR_MESSAGE,
        ) from None

    status_subtitle = {"reconciled": "Status: Reconciled", "unreconciled": "Status: Unreconciled"}.get(txn_status)
    pdf_bytes = build_simple_table_pdf(
        "Transaction Statement",
        ["Description", "Reconciled Category", "Date", "Balance", "Credit", "Debit"],
        _statement_table_rows(statement),
        subtitle=status_subtitle,
        account_name=account["nickname"],
        from_date=from_date,
        to_date=to_date,
    )
    return _pdf_response(pdf_bytes, filename="transaction-statement.pdf")


class PlanActualComparison(BaseModel):
    planned: Decimal
    actual: Decimal | None
    difference: Decimal | None


class PlanActualEntry(PlanActualComparison):
    id: UUID
    label: str
    kind: Literal["income", "expense"]
    entry_type: Literal["general", "saving", "loan_repayment"]


class PlanActualInstitution(PlanActualComparison):
    institution: str


class PlanActualLoan(BaseModel):
    loan_id: UUID
    lender: str
    kind: Literal["loan", "overdraft"] | None
    planned_repayment: Decimal
    actual_repayment: Decimal | None
    balance: Decimal | None
    overdraft_charges: Decimal | None


class PlanActualReport(BaseModel):
    plan_id: UUID
    name: str | None
    from_date: date
    to_date: date
    currency: str
    totals: dict[str, PlanActualComparison]
    entries: list[PlanActualEntry]
    savings_by_institution: list[PlanActualInstitution]
    loans: list[PlanActualLoan]


async def _load_plan_actual_report(pool: asyncpg.Pool | None, *, user_id: UUID, plan_id: UUID) -> dict:
    _require_pool(pool)
    try:
        plan = await get_money_plan(pool, user_id=user_id, plan_id=plan_id, for_report=True)
        if plan is not None:
            return build_plan_actual_report(plan)
    except Exception:
        logger.exception("Unexpected error building Plan vs Actual report for user %s and plan %s", user_id, plan_id)
        raise HTTPException(status_code=500, detail=GENERIC_ERROR_MESSAGE) from None

    raise HTTPException(status_code=404, detail="Plan not found")


@router.get("/plan-vs-actual", response_model=PlanActualReport)
async def get_plan_actual_report_endpoint(
    plan_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> dict:
    return await _load_plan_actual_report(pool, user_id=user_id, plan_id=plan_id)


@router.get("/plan-vs-actual/export.csv")
async def export_plan_actual_csv_endpoint(
    plan_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> Response:
    report = await _load_plan_actual_report(pool, user_id=user_id, plan_id=plan_id)
    return _csv_response(REPORT_COLUMNS, plan_actual_export_rows(report), filename="plan-vs-actual.csv")


@router.get("/plan-vs-actual/export.pdf")
async def export_plan_actual_pdf_endpoint(
    plan_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    pool: asyncpg.Pool | None = Depends(get_pool),
) -> Response:
    report = await _load_plan_actual_report(pool, user_id=user_id, plan_id=plan_id)
    pdf = build_simple_table_pdf(
        "Plan vs Actual", REPORT_COLUMNS, plan_actual_export_rows(report),
        subtitle=escape(report["name"]) if report["name"] else None,
        from_date=report["from_date"], to_date=report["to_date"],
    )
    return _pdf_response(pdf, filename="plan-vs-actual.pdf")
