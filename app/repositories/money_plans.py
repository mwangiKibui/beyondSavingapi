import json
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

import asyncpg

from app.services.phone_contacts import require_sms

from app.repositories.loans import get_loan_balances, get_loan_summary, get_overdraft_charges_by_loan
from app.repositories.reports import ReportFilters, _group_by_transaction, fetch_report_rows
from app.services.money_plan_actuals import plan_actuals, plan_entry_bucket
from app.services.money_plan_status import plan_end_day, plan_start_day, plan_status, plan_status_since
from app.services.money_plan_summary import summarise_money_plan

# Columns every money-plan endpoint returns. status and currency are left to
# their column defaults ('draft' and 'KES') on insert - MVP1 is
# single-currency, the same as budget_plans.
_PLAN_COLUMNS = (
    "id, name, period, starts_at, ends_at, currency, started_at, created_at, updated_at, "
    "repeat_after_end, repeat_generated_at, "
    f"{plan_status()} AS status, {plan_status_since()} AS status_since"
)
_ALERT_COLUMNS = """
    alert_category_ids, alert_templates::text, alert_level_templates::text,
    COALESCE(alert_threshold, GREATEST(50, LEAST(99, round(
        (SELECT near_threshold FROM users WHERE id = $2) * 100
    )))::int) AS alert_threshold
"""
_INSTITUTION_FIELDS = ("institution_id", "institution_other")
_SAVING_FIELDS = ("product_name", "account_id")
_LOAN_FIELDS = ("loan_id", "loan_outstanding", "loan_end_date")
_DETAIL_FIELDS = (*_INSTITUTION_FIELDS, *_SAVING_FIELDS, *_LOAN_FIELDS)
_DETAILS_BY_TYPE = {
    "general": (),
    "saving": (*_INSTITUTION_FIELDS, *_SAVING_FIELDS),
    "loan_repayment": (*_INSTITUTION_FIELDS, *_LOAN_FIELDS),
}
_ENTRY_FIELDS = ("kind", "entry_type", "label", "amount", "category_id", "expected_date", "note", *_DETAIL_FIELDS)
_ENTRY_COLUMNS = "id, plan_id, " + ", ".join(_ENTRY_FIELDS) + ", sort_order, created_at, updated_at"


async def create_money_plan(
    pool: asyncpg.Pool,
    *,
    user_id: UUID,
    name: str | None,
    period: str,
    starts_at: datetime,
    ends_at: datetime,
    repeat_after_end: bool = False,
) -> dict:
    row = await pool.fetchrow(
        f"""
        INSERT INTO money_plans (user_id, name, period, starts_at, ends_at, repeat_after_end)
        VALUES ($1, $2, $3, $4, $5, $6)
        RETURNING {_PLAN_COLUMNS}
        """,
        user_id,
        name,
        period,
        starts_at,
        ends_at,
        repeat_after_end,
    )
    return dict(row)


def _copied_expected_date(
    scheduled: date | None, source_start: date, target_start: date, last_day: date, *, calendar_months: bool,
) -> date | None:
    if scheduled is None:
        return None
    if calendar_months and source_start.day == target_start.day:
        month_delta = (target_start.year - source_start.year) * 12 + target_start.month - source_start.month
        year, month_index = divmod(scheduled.year * 12 + scheduled.month - 1 + month_delta, 12)
        shifted = date(year, month_index + 1, min(scheduled.day, monthrange(year, month_index + 1)[1]))
    else:
        shifted = target_start + (scheduled - source_start)
    return min(last_day, max(target_start, shifted))


class InvalidCopySelectionError(Exception):
    """A selected entry is no longer part of the source plan."""


async def _copy_plan_entries(
    conn: asyncpg.Connection, *, user_id: UUID, source_plan_id: UUID, target_plan_id: UUID,
    source_starts_at: datetime, starts_at: datetime, ends_at: datetime, time_zone: str,
    calendar_months: bool, entry_ids: list[UUID] | None = None,
) -> None:
    entries = await conn.fetch(
        f"SELECT {_ENTRY_COLUMNS} FROM money_plan_entries WHERE plan_id=$1 "
        "AND ($2::uuid[] IS NULL OR id=ANY($2)) ORDER BY sort_order, created_at, id",
        source_plan_id, entry_ids,
    )
    if entry_ids is not None and len(entries) != len(set(entry_ids)):
        raise InvalidCopySelectionError

    balances = await get_loan_balances(
        conn, user_id=user_id, loan_ids={e["loan_id"] for e in entries if e["loan_id"] is not None},
    )
    zone = ZoneInfo(time_zone)
    source_start = source_starts_at.astimezone(zone).date()
    target_start = starts_at.astimezone(zone).date()
    last_day = (ends_at - timedelta(microseconds=1)).astimezone(zone).date()
    copies = []
    for entry in entries:
        line = dict(entry)
        line["expected_date"] = _copied_expected_date(
            line["expected_date"], source_start, target_start, last_day, calendar_months=calendar_months,
        )
        # Deleted loans retain their historical link and saved snapshot.
        line["loan_outstanding"] = balances.get(line["loan_id"], line["loan_outstanding"])
        copies.append((target_plan_id, *(line[field] for field in _ENTRY_FIELDS), line["sort_order"]))
    fields = ("plan_id", *_ENTRY_FIELDS, "sort_order")
    params = ", ".join(f"${i}" for i in range(1, len(fields) + 1))
    await conn.executemany(
        f"INSERT INTO money_plan_entries ({', '.join(fields)}, created_at, updated_at) "
        f"SELECT {params}, stamp, stamp FROM clock_timestamp() AS stamp",
        copies,
    )


def _plan_alert_messages(plan: asyncpg.Record) -> dict[str, dict[str, str]]:
    messages = json.loads(plan["alert_level_templates"])
    if messages:
        return messages
    levels = (str(plan["alert_threshold"]), "100", "101")
    return {channel: dict.fromkeys(levels, message) for channel, message in json.loads(plan["alert_templates"]).items()}


async def _copy_plan_alerts(conn: asyncpg.Connection, source: asyncpg.Record, target_id: UUID, selection: dict) -> None:
    selected_categories = set(selection["category_ids"])
    source_messages = _plan_alert_messages(source)
    try:
        messages = {
            channel: {level: source_messages[channel][level] for level in levels}
            for channel, levels in selection["levels"].items() if levels
        }
    except KeyError:
        raise InvalidCopySelectionError from None
    if not selected_categories.issubset(source["alert_category_ids"]):
        raise InvalidCopySelectionError
    if not selected_categories or not messages:
        return

    await conn.execute("""
        WITH eligible AS (
            SELECT category_id FROM money_plan_entries
            WHERE plan_id = $1 AND kind = 'expense' AND entry_type = 'general' AND category_id = ANY($2::uuid[])
            GROUP BY category_id HAVING SUM(amount) > 0
        ), selected AS (
            SELECT array_agg(category_id ORDER BY category_id) AS category_ids FROM eligible HAVING count(*) > 0
        )
        UPDATE money_plans
        SET alert_category_ids = selected.category_ids, alert_level_templates = $3::jsonb
        FROM selected WHERE id = $1
    """, target_id, list(selected_categories), json.dumps(messages))


async def duplicate_money_plan(
    pool: asyncpg.Pool, *, user_id: UUID, plan_id: UUID, name: str | None, period: str,
    starts_at: datetime, ends_at: datetime, time_zone: str, request_id: UUID | None, inherit_name: bool,
    entry_ids: list[UUID] | None = None, repeat_after_end: bool = False, alerts: dict | None = None,
) -> dict | None:
    # Scope retry keys to both owner and source. Concurrent submissions use the same
    # primary key and ON CONFLICT waits for the first copy to commit or roll back.
    draft_id = uuid5(user_id, f"duplicate:{plan_id}:{request_id}") if request_id else uuid4()
    async with pool.acquire() as conn, conn.transaction():
        # Entry mutations lock the parent FOR UPDATE. The share lock keeps the
        # source and all its entries together while allowing independent copies.
        source = await conn.fetchrow(
            f"""
            SELECT name, period, starts_at, currency, {_ALERT_COLUMNS}
            FROM money_plans WHERE id=$1 AND user_id=$2 FOR SHARE
            """,
            plan_id, user_id,
        )
        if source is None:
            return None
        created = await conn.fetchval("""
            INSERT INTO money_plans(id,user_id,name,period,starts_at,ends_at,currency,repeat_after_end)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (id) DO NOTHING RETURNING id""",
            draft_id, user_id, source["name"] if inherit_name else name, period, starts_at, ends_at,
            source["currency"], repeat_after_end,
        )
        if created:
            await _copy_plan_entries(
                conn, user_id=user_id, source_plan_id=plan_id, target_plan_id=draft_id,
                source_starts_at=source["starts_at"], starts_at=starts_at, ends_at=ends_at, time_zone=time_zone,
                calendar_months=period == source["period"] and period in {"monthly", "annual"},
                entry_ids=entry_ids,
            )
            if alerts is not None:
                if alerts["category_ids"] and alerts["levels"].get("sms"):
                    await require_sms(conn, user_id)
                await _copy_plan_alerts(conn, source, draft_id, alerts)
        plans = await list_money_plans(conn, user_id=user_id, status=None, plan_id=draft_id)
        return plans[0]


def _alert_levels_json(changes: dict) -> str | None:
    if "alert_level_templates" in changes:
        return json.dumps(changes["alert_level_templates"])
    if "alert_templates" in changes:
        return "{}"
    return None


async def update_money_plan(
    pool: asyncpg.Pool, *, user_id: UUID, plan_id: UUID, changes: dict,
) -> dict | Literal["not_found", "not_draft", "invalid_window", "loan_currency_conflict"]:
    # Entry writers take this same lock before checking the plan currency.
    async with pool.acquire() as conn, conn.transaction():
        status = await _locked_plan_status(conn, user_id=user_id, plan_id=plan_id)
        if status is None:
            return "not_found"
        if status == "archived":
            return "not_draft"
        templates = changes.get("alert_level_templates", changes.get("alert_templates", {}))
        if templates.get("sms"):
            await require_sms(conn, user_id)
        if "currency" in changes and await conn.fetchval(
            """SELECT EXISTS (
                   SELECT 1 FROM money_plan_entries e JOIN loans_all l ON l.id = e.loan_id
                   WHERE e.plan_id = $1 AND l.currency <> $2
               )""", plan_id, changes["currency"],
        ):
            return "loan_currency_conflict"
        try:
            row = await conn.fetchrow(
                f"""
                UPDATE money_plans
                SET name = CASE WHEN $3 THEN $4 ELSE name END,
                    period = COALESCE($5, period),
                    starts_at = COALESCE($6, starts_at),
                    ends_at = COALESCE($7, ends_at),
                    currency = COALESCE($8, currency),
                    alert_category_ids = CASE WHEN $9::uuid[] IS NULL THEN alert_category_ids ELSE ARRAY(
                        SELECT DISTINCT e.category_id
                        FROM money_plan_entries e
                        WHERE e.plan_id = $1 AND e.kind = 'expense' AND e.entry_type = 'general'
                          AND e.amount > 0 AND e.category_id = ANY($9::uuid[])
                    ) END,
                    alert_templates = COALESCE($10::jsonb, alert_templates),
                    alert_threshold = CASE WHEN $11 THEN $12 ELSE alert_threshold END,
                    alert_level_templates = COALESCE($13::jsonb, alert_level_templates),
                    repeat_after_end = COALESCE($14, repeat_after_end),
                    updated_at = clock_timestamp()
                WHERE id = $1 AND user_id = $2
                RETURNING {_PLAN_COLUMNS}
                """,
                plan_id, user_id, "name" in changes, changes.get("name"), changes.get("period"),
                changes.get("starts_at"), changes.get("ends_at"), changes.get("currency"),
                changes.get("alert_category_ids"), json.dumps(changes["alert_templates"]) if "alert_templates" in changes else None,
                "alert_threshold" in changes, changes.get("alert_threshold"),
                _alert_levels_json(changes), changes.get("repeat_after_end"),
            )
        except asyncpg.CheckViolationError as exc:
            if exc.constraint_name == "money_plans_window_order":
                return "invalid_window"
            raise
        return dict(row)


async def list_money_plans(
    pool: asyncpg.Pool | asyncpg.Connection, *, user_id: UUID, status: str | None, plan_id: UUID | None = None,
) -> list[dict]:
    # One row per plan with its line totals split by type. LEFT JOIN so a
    # plan with no lines yet still appears (all totals 0). Income lines are
    # always 'general' (money_plan_entries_income_is_general), so kind alone
    # identifies them; expenses split three ways on entry_type.
    status_sql = plan_status("p.")
    rows = await pool.fetch(
        f"""
        SELECT p.id, p.name, p.period, p.starts_at, p.ends_at, p.currency, p.started_at,
               p.created_at, p.updated_at, p.repeat_after_end, p.repeat_generated_at,
               {status_sql} AS status, {plan_status_since("p.")} AS status_since,
               COUNT(e.id) AS entry_count,
               COALESCE(SUM(e.amount) FILTER (WHERE e.kind = 'income'), 0.00) AS income,
               COALESCE(SUM(e.amount) FILTER (WHERE e.kind = 'expense' AND e.entry_type = 'general'), 0.00)
                   AS spending,
               COALESCE(SUM(e.amount) FILTER (WHERE e.entry_type = 'loan_repayment'), 0.00) AS loan_repayments,
               COALESCE(SUM(e.amount) FILTER (WHERE e.entry_type = 'saving'), 0.00) AS savings
        FROM money_plans p
        LEFT JOIN money_plan_entries e ON e.plan_id = p.id
        WHERE p.user_id = $1
          AND ($2::text IS NULL OR {status_sql} = $2)
          AND ($3::uuid IS NULL OR p.id = $3)
        GROUP BY p.id
        ORDER BY p.starts_at DESC, p.created_at DESC
        """,
        user_id,
        status,
        plan_id,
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


async def start_money_plan(pool: asyncpg.Pool, *, user_id: UUID, plan_id: UUID) -> dict | str:
    row = await pool.fetchrow(
        f"""
        UPDATE money_plans
        SET started_at = now(), updated_at = clock_timestamp()
        WHERE id = $1 AND user_id = $2 AND {plan_status()} = 'draft'
        RETURNING {_PLAN_COLUMNS}
        """,
        plan_id, user_id,
    )
    if row is not None:
        return dict(row)
    return await _failed_draft_action(pool, user_id=user_id, plan_id=plan_id)


async def delete_money_plan(pool: asyncpg.Pool, *, user_id: UUID, plan_id: UUID) -> bool:
    deleted_id = await pool.fetchval(
        "DELETE FROM money_plans WHERE id = $1 AND user_id = $2 RETURNING id",
        plan_id, user_id,
    )
    return deleted_id is not None


async def _failed_draft_action(pool: asyncpg.Pool, *, user_id: UUID, plan_id: UUID) -> str:
    exists = await pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM money_plans WHERE id = $1 AND user_id = $2)", plan_id, user_id
    )
    return "not_draft" if exists else "not_found"


async def get_money_plan(
    pool: asyncpg.Pool, *, user_id: UUID, plan_id: UUID, for_report: bool = False,
) -> dict | None:
    # Read the plan and its ordered lines from the same snapshot, even when
    # another request edits the plan between the two queries.
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        plan = await conn.fetchrow(
            f"""
            SELECT {_PLAN_COLUMNS}, {_ALERT_COLUMNS}, {plan_start_day()} AS first_day, {plan_end_day()} AS last_day
            FROM money_plans WHERE id = $1 AND user_id = $2
            """, plan_id, user_id,
        )
        if plan is None:
            return None
        rows = await conn.fetch(
            """
            SELECT e.*, i.name AS institution_name, a.nickname AS account_name, a.provider AS account_provider,
                   COALESCE(lender.name, loan.lender_other) AS loan_lender_name, loan.kind AS loan_kind
            FROM money_plan_entries e
            LEFT JOIN institutions i ON i.id = e.institution_id
            LEFT JOIN accounts a ON a.id = e.account_id AND a.user_id = $2
            LEFT JOIN loans_all loan ON loan.id = e.loan_id AND loan.user_id = $2
            LEFT JOIN institutions lender ON lender.id = loan.institution_id
            WHERE e.plan_id = $1
            ORDER BY e.sort_order, e.created_at, e.id
            """,
            plan_id, user_id,
        )
        actual_details = {}
        if for_report or plan["status"] == "closed":
            report_rows = await fetch_report_rows(conn, ReportFilters(
                user_id=user_id, currency=plan["currency"], from_date=plan["first_day"], to_date=plan["last_day"],
            ))
            actual, entry_actuals = plan_actuals(_group_by_transaction(report_rows), rows, plan_id=plan_id)
            actual_details = {"actual": actual, "entry_actuals": entry_actuals}
        if plan["status"] == "closed" and not for_report:
            unallocated = await conn.fetchrow("""
                SELECT COUNT(*) AS count, COALESCE(SUM(t.amount), 0.00) AS amount
                FROM transactions t JOIN accounts a ON a.id = t.account_id
                WHERE a.user_id = $1 AND t.currency = $2 AND t.txn_date BETWEEN $3 AND $4
                  AND t.amount > 0 AND NOT EXISTS (SELECT 1 FROM allocations al WHERE al.transaction_id = t.id)
            """, user_id, plan["currency"], plan["first_day"], plan["last_day"])
            actual_details["unallocated"] = dict(unallocated)
        if for_report:
            loan_ids = {row["loan_id"] for row in rows if row["loan_id"] is not None}
            actual_details["loan_balances"] = await get_loan_balances(conn, user_id=user_id, loan_ids=loan_ids)
            actual_details["overdraft_charges"] = await get_overdraft_charges_by_loan(
                conn, user_id=user_id, loan_ids=loan_ids, from_date=plan["first_day"], to_date=plan["last_day"],
            )

    totals = dict.fromkeys(("income", "spending", "savings", "loan_repayments"), Decimal("0.00"))
    for row in rows:
        totals[plan_entry_bucket(row)] += row["amount"]
    return {
        **plan,
        **actual_details,
        "alert_level_templates": _plan_alert_messages(plan),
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


async def _validate_entry(conn, *, user_id: UUID, entry: dict, previous: dict) -> str | None:
    if entry["kind"] == "income" and entry["entry_type"] != "general":
        return "invalid_entry_type"
    allowed = _DETAILS_BY_TYPE[entry["entry_type"]]
    if any(entry.get(field) is not None for field in _DETAIL_FIELDS if field not in allowed):
        return "invalid_details"
    if entry.get("institution_id") is not None and entry.get("institution_other") is not None:
        return "conflicting_institution"
    if not await _category_matches(conn, category_id=entry.get("category_id"), user_id=user_id, kind=entry["kind"]):
        return "invalid_category"

    institution = entry.get("institution_id")
    institution_changed = institution != previous.get("institution_id") or entry["entry_type"] != previous.get("entry_type")
    if institution is not None and institution_changed:
        ok = await conn.fetchval(
            """SELECT id FROM institutions WHERE id = $1 AND retired_at IS NULL
               AND ($2::text <> 'saving' OR type <> 'digital_lender') FOR SHARE""",
            institution, entry["entry_type"],
        )
        if ok is None:
            return "invalid_institution"
    account = entry.get("account_id")
    if account is not None and account != previous.get("account_id"):
        ok = await conn.fetchval(
            """SELECT id FROM accounts WHERE id = $1 AND user_id = $2 AND is_active
               AND account_type NOT IN ('loan', 'overdraft') FOR SHARE""", account, user_id,
        )
        if ok is None:
            return "invalid_account"
    return None


async def _apply_loan_selection(
    conn, *, user_id: UUID, plan_id: UUID, updated: dict, changes: dict, previous: dict,
) -> str | None:
    loan_id = updated.get("loan_id")
    if loan_id is None:
        return None
    if updated["entry_type"] != "loan_repayment":
        return "invalid_details"
    if any(changes.get(field) is not None for field in _INSTITUTION_FIELDS):
        return "conflicting_lender"
    if loan_id == previous.get("loan_id"):
        return None

    # Lock the selected loan so payoff or deletion cannot overtake validation.
    # The caller already holds the parent plan lock, including its currency.
    eligible = await conn.fetchval(
        """SELECT l.id FROM loans l JOIN money_plans p ON p.id = $2 AND p.currency = l.currency
           WHERE l.user_id = $1 AND l.id = $3 AND l.status = 'active' FOR SHARE OF l""",
        user_id, plan_id, loan_id,
    )
    if eligible is None:
        return "invalid_loan"
    for field in _INSTITUTION_FIELDS:
        updated[field] = None
    if "loan_outstanding" not in changes or "amount" not in changes:
        summary = await get_loan_summary(conn, user_id=user_id, loan_id=loan_id)
        if "loan_outstanding" not in changes:
            updated["loan_outstanding"] = summary["balance"]
        if "amount" not in changes:
            amount = summary["instalment"]
            if amount is None and summary["repayment_frequency"] == "once":
                amount = summary["balance"]
            if amount is None:
                return "missing_amount"
            updated["amount"] = amount
    return None


async def add_money_plan_entry(pool: asyncpg.Pool, *, plan_id: UUID, user_id: UUID, **fields) -> dict | str:
    entries = await add_money_plan_entries(pool, plan_id=plan_id, user_id=user_id, entries=[fields])
    return entries if isinstance(entries, str) else entries[0]


async def add_money_plan_entries(
    pool: asyncpg.Pool, *, plan_id: UUID, user_id: UUID, entries: list[dict],
) -> list[dict] | str:
    async with pool.acquire() as conn, conn.transaction():
        plan_status = await _locked_plan_status(conn, plan_id=plan_id, user_id=user_id)
        if plan_status is None:
            return "not_found"
        if plan_status != "draft":
            return "not_draft"

        prepared = []
        for fields in entries:
            entry = {"entry_type": "general", **fields}
            invalid = await _apply_loan_selection(
                conn, user_id=user_id, plan_id=plan_id, updated=entry, changes=fields, previous={},
            )
            if invalid:
                return invalid
            invalid = await _validate_entry(conn, user_id=user_id, entry=entry, previous={})
            if invalid:
                return invalid
            prepared.append(entry)

        columns = ", ".join(_ENTRY_FIELDS)
        parameters = ", ".join(f"${i}" for i in range(2, len(_ENTRY_FIELDS) + 2))
        saved = []
        for entry in prepared:
            row = await conn.fetchrow(
                f"""
                INSERT INTO money_plan_entries (plan_id, {columns}, sort_order)
                VALUES ($1, {parameters}, (SELECT COALESCE(MAX(sort_order), -1) + 1 FROM money_plan_entries WHERE plan_id = $1))
                RETURNING {_ENTRY_COLUMNS}
                """,
                plan_id, *(entry.get(name) for name in _ENTRY_FIELDS),
            )
            saved.append(dict(row))
        await conn.execute("UPDATE money_plans SET updated_at = clock_timestamp() WHERE id = $1", plan_id)
        return saved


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
) -> dict | str:
    async with pool.acquire() as conn, conn.transaction():
        entry = await _editable_entry(conn, user_id=user_id, plan_id=plan_id, entry_id=entry_id)
        if isinstance(entry, str):
            return entry
        updated = entry | changes
        if updated["entry_type"] != entry["entry_type"]:
            # Keep shared information, and discard omitted details specific to the old type.
            for field in _DETAIL_FIELDS:
                if field not in _DETAILS_BY_TYPE[updated["entry_type"]] and field not in changes:
                    updated[field] = None
        invalid = await _apply_loan_selection(
            conn, user_id=user_id, plan_id=plan_id, updated=updated, changes=changes, previous=entry,
        )
        if invalid:
            return invalid
        invalid = await _validate_entry(conn, user_id=user_id, entry=updated, previous=entry)
        if invalid:
            return invalid
        assignments = ", ".join(f"{name}=${i}" for i, name in enumerate(_ENTRY_FIELDS, start=3))
        row = await conn.fetchrow(
            f"""
            UPDATE money_plan_entries SET {assignments}, updated_at=clock_timestamp()
            WHERE plan_id=$1 AND id=$2 RETURNING {_ENTRY_COLUMNS}
            """,
            plan_id, entry_id, *(updated[name] for name in _ENTRY_FIELDS),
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
