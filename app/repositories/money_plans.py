from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

import asyncpg

from app.services.money_plan_summary import summarise_money_plan

# Columns every money-plan endpoint returns. status and currency are left to
# their column defaults ('draft' and 'KES') on insert - MVP1 is
# single-currency, the same as budget_plans.
_PLAN_COLUMNS = "id, name, period, starts_at, ends_at, currency, status, converted_at, created_at, updated_at"
_ENTRY_COLUMNS = (
    "id, plan_id, kind, entry_type, label, amount, category_id, expected_date, note, sort_order, created_at, updated_at"
)


async def create_money_plan(
    pool: asyncpg.Pool,
    *,
    user_id: UUID,
    name: str | None,
    period: str,
    starts_at: datetime,
    ends_at: datetime,
) -> dict:
    # Unlike budget_plans, overlapping windows are allowed: a money plan is a
    # sketch, and drafting two versions of the same month side by side is
    # expected. The one-plan-per-period rule only bites when a plan is
    # converted into a budget plan (ab-238).
    row = await pool.fetchrow(
        f"""
        INSERT INTO money_plans (user_id, name, period, starts_at, ends_at)
        VALUES ($1, $2, $3, $4, $5)
        RETURNING {_PLAN_COLUMNS}
        """,
        user_id,
        name,
        period,
        starts_at,
        ends_at,
    )
    return dict(row)


async def update_money_plan(
    pool: asyncpg.Pool, *, user_id: UUID, plan_id: UUID, changes: dict,
) -> dict | Literal["not_found", "not_draft", "invalid_window"]:
    # Merge against the current row in one UPDATE so concurrent patches preserve
    # omitted fields. Only the optional name distinguishes an explicit null.
    try:
        row = await pool.fetchrow(
            f"""
            UPDATE money_plans
            SET name = CASE WHEN $3 THEN $4 ELSE name END,
                period = COALESCE($5, period),
                starts_at = COALESCE($6, starts_at),
                ends_at = COALESCE($7, ends_at),
                currency = COALESCE($8, currency),
                updated_at = clock_timestamp()
            WHERE id = $1 AND user_id = $2 AND status = 'draft'
            RETURNING {_PLAN_COLUMNS}
            """,
            plan_id, user_id, "name" in changes, changes.get("name"), changes.get("period"),
            changes.get("starts_at"), changes.get("ends_at"), changes.get("currency"),
        )
    except asyncpg.CheckViolationError as exc:
        if exc.constraint_name == "money_plans_window_order":
            return "invalid_window"
        raise
    if row is not None:
        return dict(row)
    exists = await pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM money_plans WHERE id = $1 AND user_id = $2)", plan_id, user_id,
    )
    return "not_draft" if exists else "not_found"


async def list_money_plans(pool: asyncpg.Pool, *, user_id: UUID, status: str | None) -> list[dict]:
    # One row per plan with its line totals split by type. LEFT JOIN so a
    # plan with no lines yet still appears (all totals 0). Income lines are
    # always 'general' (money_plan_entries_income_is_general), so kind alone
    # identifies them; expenses split three ways on entry_type.
    rows = await pool.fetch(
        """
        SELECT p.id, p.name, p.period, p.starts_at, p.ends_at, p.currency, p.status,
               p.converted_at, p.created_at, p.updated_at,
               COUNT(e.id) AS entry_count,
               COALESCE(SUM(e.amount) FILTER (WHERE e.kind = 'income'), 0.00) AS income,
               COALESCE(SUM(e.amount) FILTER (WHERE e.kind = 'expense' AND e.entry_type = 'general'), 0.00)
                   AS spending,
               COALESCE(SUM(e.amount) FILTER (WHERE e.entry_type = 'loan_repayment'), 0.00) AS loan_repayments,
               COALESCE(SUM(e.amount) FILTER (WHERE e.entry_type = 'saving'), 0.00) AS savings
        FROM money_plans p
        LEFT JOIN money_plan_entries e ON e.plan_id = p.id
        WHERE p.user_id = $1
          AND ($2::text IS NULL OR p.status = $2)
        GROUP BY p.id
        ORDER BY p.starts_at DESC, p.created_at DESC
        """,
        user_id,
        status,
    )

    plans = []
    for row in rows:
        plan = dict(row)
        plan["summary"] = summarise_money_plan(
            income=plan.pop("income"),
            spending=plan.pop("spending"),
            loan_repayments=plan.pop("loan_repayments"),
            savings=plan.pop("savings"),
        )
        plans.append(plan)
    return plans


async def delete_draft_money_plan(pool: asyncpg.Pool, *, user_id: UUID, plan_id: UUID) -> str:
    """Deletes the plan (and, by cascade, its entries) only while it's a draft.

    Returns "deleted", "not_found" (missing or another user's), or "not_draft".
    The status check sits in the DELETE itself, so a plan converted in another
    tab between the two queries is never removed.
    """
    result = await pool.execute(
        "DELETE FROM money_plans WHERE id = $1 AND user_id = $2 AND status = 'draft'",
        plan_id,
        user_id,
    )
    if result != "DELETE 0":
        return "deleted"

    exists = await pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM money_plans WHERE id = $1 AND user_id = $2)", plan_id, user_id
    )
    return "not_draft" if exists else "not_found"


async def get_money_plan(pool: asyncpg.Pool, *, user_id: UUID, plan_id: UUID) -> dict | None:
    # Read the plan and its ordered lines from the same snapshot, even when
    # another request edits the plan between the two queries.
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        plan = await conn.fetchrow(
            f"SELECT {_PLAN_COLUMNS} FROM money_plans WHERE id = $1 AND user_id = $2", plan_id, user_id
        )
        if plan is None:
            return None
        rows = await conn.fetch(
            f"""
            SELECT {_ENTRY_COLUMNS}
            FROM money_plan_entries WHERE plan_id = $1
            ORDER BY sort_order, created_at, id
            """,
            plan_id,
        )

    totals = dict.fromkeys(("income", "spending", "savings", "loan_repayments"), Decimal("0.00"))
    expense_totals = {"general": "spending", "saving": "savings", "loan_repayment": "loan_repayments"}
    for row in rows:
        bucket = "income" if row["kind"] == "income" else expense_totals[row["entry_type"]]
        totals[bucket] += row["amount"]
    return {
        **plan,
        "entries": [dict(row) for row in rows],
        "entry_count": len(rows),
        "summary": summarise_money_plan(**totals),
    }


async def _locked_plan_status(conn, *, plan_id: UUID, user_id: UUID) -> str | None:
    # Every entry writer locks its parent first. Concurrent writes to one plan
    # therefore see the preceding committed edits and the current plan status.
    return await conn.fetchval(
        "SELECT status FROM money_plans WHERE id = $1 AND user_id = $2 FOR UPDATE", plan_id, user_id,
    )


async def _category_matches(conn, *, category_id: UUID | None, user_id: UUID, kind: str) -> bool:
    if category_id is None:
        return True
    return await conn.fetchval(
        "SELECT id FROM categories WHERE id = $1 AND user_id = $2 AND type = $3 FOR SHARE",
        category_id, user_id, kind,
    ) is not None


async def add_money_plan_entry(
    pool: asyncpg.Pool,
    *,
    plan_id: UUID,
    user_id: UUID,
    kind: str,
    entry_type: str,
    label: str,
    amount: Decimal,
    category_id: UUID | None,
    expected_date: date | None,
    note: str | None,
) -> dict | Literal["not_found", "not_draft", "invalid_category"]:
    async with pool.acquire() as conn, conn.transaction():
        plan_status = await _locked_plan_status(conn, plan_id=plan_id, user_id=user_id)
        if plan_status is None:
            return "not_found"
        if plan_status != "draft":
            return "not_draft"
        if not await _category_matches(conn, category_id=category_id, user_id=user_id, kind=kind):
            return "invalid_category"

        row = await conn.fetchrow(
            f"""
            INSERT INTO money_plan_entries (plan_id, kind, entry_type, label, amount, category_id, expected_date,
                                            note, sort_order)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8,
                    (SELECT COALESCE(MAX(sort_order), -1) + 1 FROM money_plan_entries WHERE plan_id = $1))
            RETURNING {_ENTRY_COLUMNS}
            """,
            plan_id, kind, entry_type, label, amount, category_id, expected_date, note,
        )
        await conn.execute("UPDATE money_plans SET updated_at = clock_timestamp() WHERE id = $1", plan_id)
        return dict(row)


async def _editable_entry(conn, *, user_id: UUID, plan_id: UUID, entry_id: UUID) -> dict | Literal["not_found", "not_draft"]:
    plan_status = await _locked_plan_status(conn, plan_id=plan_id, user_id=user_id)
    if plan_status is None:
        return "not_found"
    row = await conn.fetchrow(
        f"SELECT {_ENTRY_COLUMNS} FROM money_plan_entries WHERE plan_id = $1 AND id = $2 FOR UPDATE",
        plan_id, entry_id,
    )
    if row is None:
        return "not_found"
    if plan_status != "draft":
        return "not_draft"
    return dict(row)


async def update_money_plan_entry(
    pool: asyncpg.Pool, *, user_id: UUID, plan_id: UUID, entry_id: UUID, changes: dict,
) -> dict | Literal["not_found", "not_draft", "invalid_entry_type", "invalid_category"]:
    async with pool.acquire() as conn, conn.transaction():
        entry = await _editable_entry(conn, user_id=user_id, plan_id=plan_id, entry_id=entry_id)
        if isinstance(entry, str):
            return entry
        entry.update(changes)
        if entry["kind"] == "income" and entry["entry_type"] != "general":
            return "invalid_entry_type"
        if not await _category_matches(conn, category_id=entry["category_id"], user_id=user_id, kind=entry["kind"]):
            return "invalid_category"
        row = await conn.fetchrow(
            f"""
            UPDATE money_plan_entries
            SET kind=$3, entry_type=$4, label=$5, amount=$6, category_id=$7, expected_date=$8,
                note=$9, updated_at=clock_timestamp()
            WHERE plan_id=$1 AND id=$2 RETURNING {_ENTRY_COLUMNS}
            """,
            plan_id, entry_id, entry["kind"], entry["entry_type"], entry["label"], entry["amount"],
            entry["category_id"], entry["expected_date"], entry["note"],
        )
        await conn.execute("UPDATE money_plans SET updated_at = clock_timestamp() WHERE id = $1", plan_id)
        return dict(row)


async def delete_money_plan_entry(
    pool: asyncpg.Pool, *, user_id: UUID, plan_id: UUID, entry_id: UUID,
) -> Literal["not_found", "not_draft", "deleted"]:
    async with pool.acquire() as conn, conn.transaction():
        entry = await _editable_entry(conn, user_id=user_id, plan_id=plan_id, entry_id=entry_id)
        if isinstance(entry, str):
            return entry
        await conn.execute("DELETE FROM money_plan_entries WHERE plan_id = $1 AND id = $2", plan_id, entry_id)
        await conn.execute("UPDATE money_plans SET updated_at = clock_timestamp() WHERE id = $1", plan_id)
        return "deleted"
