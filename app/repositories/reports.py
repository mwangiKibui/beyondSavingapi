from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

import asyncpg

from app.services.money_plan_status import plan_end_day, plan_start_day
from app.services.row_kind import (
    BUCKET,
    CASH_SUB_LEDGER_SQL,
    DEBT_ACCOUNT_TYPES_SQL,
    debt_principal,
    effective_handling_sql,
    allocation_transfer_saving,
    counted_amount,
    is_transfer_allocation_sql,
    kind_of_row,
    saved_amount,
    transaction_kind,
    transaction_refund,
    transaction_saving,
    unhandled_fuliza_principal_sql,
)

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class ReportFilters:
    """The one filter set shared across GET /reports, the CSV export, and
    the PDF export (ab-82/83/84/85/127) - built once per request by the
    router (see app/api/reports.py's _build_filters) and threaded through
    to fetch_report_rows, so all three endpoints are guaranteed to
    aggregate the exact same underlying rows instead of risking three
    independently-built WHERE clauses drifting apart.

    currency is never optional here - the router resolves the caller's
    own users.default_currency before constructing this, per
    docs/schema.sql's own comment on that column: reports are
    currency-FILTERED, never summed across currencies.
    """

    user_id: UUID
    currency: str
    account_id: UUID | None = None
    from_date: date | None = None
    to_date: date | None = None
    direction: str | None = None


async def resolve_report_currency(pool: asyncpg.Pool, *, user_id: UUID, currency: str | None) -> str:
    """currency defaults to the caller's own users.default_currency when
    the client doesn't pass one explicitly (docs/schema.sql's own comment
    on that column - the filter pre-selects this, it's never a conversion
    target)."""
    if currency is not None:
        return currency
    return await pool.fetchval("SELECT default_currency FROM users WHERE id = $1", user_id)


async def fetch_report_rows(pool: asyncpg.Pool | asyncpg.Connection, filters: ReportFilters) -> list[dict]:
    """One row per (transaction, allocation) pair matching the filters -
    LEFT JOIN so a transaction with zero allocations still appears once,
    with every allocation-side column NULL. This is the single query
    behind GET /reports, the CSV export, and the PDF export
    (ab-82/83/84/85/127); every aggregate those three produce is derived
    in Python (see build_report/build_csv_rows below) from this one
    result set, so they can never disagree with each other the way three
    independently-aggregated SQL queries risk doing.

    Mirrors budget_plans.py/notifications.py's own join pattern
    (allocations -> transactions -> accounts, scoped by user_id via
    accounts.user_id) and transactions.py's list_transactions
    ($N::type IS NULL OR ...) optional-filter convention for
    account_id/from/to/direction. currency scopes the TRANSACTION set to
    exactly the report's one currency - never a cross-currency sum.
    """
    rows = await pool.fetch(
        f"""
        SELECT
            t.id AS transaction_id,
            t.account_id,
            t.txn_date,
            t.amount AS txn_amount,
            t.currency AS txn_currency,
            t.direction,
            t.counterparty,
            t.description,
            {effective_handling_sql()} AS handled_as,
            t.transfer_group_id,
            sl.role AS sub_ledger_role,
            acc.account_type,
            acc.nickname AS account_nickname,
            a.id AS allocation_id, a.loan_role, a.loan_id, a.source_account_id, a.money_plan_entry_id, a.money_plan_id,
            a.category_id,
            c.name AS category_name,
            c.type AS category_type,
            c.entry_type AS category_entry_type,
            a.transfer_reason_id,
            src_acc.account_type AS source_account_type,
            src_sl.role AS source_sub_ledger_role,
            a.original_amount,
            a.amount AS alloc_amount,
            a.currency AS alloc_currency
        FROM transactions t
        JOIN accounts acc ON acc.id = t.account_id
        LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id
        LEFT JOIN allocations a ON a.transaction_id = t.id
        LEFT JOIN categories c ON c.id = a.category_id
        LEFT JOIN accounts src_acc ON src_acc.id = a.source_account_id
        LEFT JOIN sub_ledgers src_sl ON src_sl.id = a.source_sub_ledger_id
        WHERE acc.user_id = $1
          AND acc.account_type NOT IN {DEBT_ACCOUNT_TYPES_SQL} AND {CASH_SUB_LEDGER_SQL}
          AND NOT ({unhandled_fuliza_principal_sql("acc")})
          AND t.currency = $2
          AND ($3::uuid IS NULL OR t.account_id = $3)
          AND ($4::date IS NULL OR t.txn_date >= $4)
          AND ($5::date IS NULL OR t.txn_date <= $5)
          AND ($6::text IS NULL OR t.direction = $6)
        ORDER BY t.txn_date DESC, t.id, a.created_at
        """,
        filters.user_id,
        filters.currency,
        filters.account_id,
        filters.from_date,
        filters.to_date,
        filters.direction,
    )
    return [dict(row) for row in rows]


def _group_by_transaction(rows: list[dict]) -> dict[UUID, list[dict]]:
    """Groups fetch_report_rows' flat (transaction, allocation) rows back
    into one list per transaction, preserving the SQL's own
    txn_date DESC ordering (dicts preserve insertion order, and each
    transaction's rows are contiguous since the query orders by
    t.id after txn_date)."""
    grouped: dict[UUID, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row["transaction_id"], []).append(row)
    return grouped


def build_report(rows: list[dict], *, currency: str) -> dict:
    """Pure-Python aggregation over fetch_report_rows' own result set -
    the shared data backing GET /reports (ab-82/83/127). Every figure
    below is derived from this exact set of rows, which is what keeps
    the JSON report, the CSV export, and the PDF export from ever
    disagreeing with each other.

    - total_in/total_out: sum of a transaction's own amount, per
      direction, EXCLUDING any transaction that has at least one
      transfer-shaped allocation (ab-79: "excludes transfer-tagged
      transactions" - the whole transaction is netted out, even the
      portion not covered by the transfer allocation). Saving (ab-259) is
      neither: a row handled as saving is left out, and the part of a
      payment filed under a saving category comes off total_out.
    - total_saving: net money into savings (transaction_saving above),
      Funds transfers into / out of savings places included (ab-293);
      net = total_in - total_out - total_saving.
    - by_category: sum of allocation amounts grouped by category_id,
      for allocations with a real category_id and no transfer_reason_id.
    - reconciled_no_category_total: sum of allocation amounts where both
      category_id and transfer_reason_id are NULL (ab-124's deliberate
      "reconciled, no category" state).
    - unreconciled_total: per transaction, its own amount minus the sum
      of its own allocations' amounts, floored at 0, summed across every
      matching transaction - a transfer-tagged transaction can still
      have an unreconciled remainder if only partially allocated, so
      this is computed independently of the transfer exclusion above.
    """
    total_in = ZERO
    total_out = ZERO
    total_saving = ZERO
    unreconciled_total = ZERO
    reconciled_no_category_total = ZERO
    by_category: dict[UUID, dict] = {}

    for alloc_rows in _group_by_transaction(rows).values():
        first = alloc_rows[0]
        txn_amount = first["txn_amount"]
        direction = first["direction"]

        kind = transaction_kind(alloc_rows)
        if kind == "borrowed":
            continue
        allocated = sum(
            (row.get("original_amount", row["alloc_amount"]) for row in alloc_rows if row["allocation_id"] is not None),
            ZERO,
        )

        # A transfer into or out of a savings place moves the Saving bucket.
        saving = transaction_saving(alloc_rows)
        total_saving += saving
        if kind == "counted":
            cash_amount = txn_amount - debt_principal(alloc_rows)
            if direction == "in":
                # ab-286: the part filed as a refund comes off money out.
                refund = transaction_refund(alloc_rows)
                total_in += cash_amount - refund
                total_out -= refund
            else:
                total_out += cash_amount - saving

        remainder = txn_amount - allocated
        if remainder > ZERO:
            unreconciled_total += remainder

        for row in alloc_rows:
            if row["allocation_id"] is None:
                continue
            row_kind = kind_of_row(row)
            if row_kind in ("transfer", "borrowed"):
                continue
            if row["category_id"] is None:
                if row_kind != "saving":
                    reconciled_no_category_total += row["alloc_amount"]
                continue
            bucket = by_category.setdefault(
                row["category_id"],
                {
                    "category_id": row["category_id"],
                    "category_name": row["category_name"],
                    "category_type": row["category_type"],
                    "entry_type": row.get("category_entry_type") or "general",
                    "total": ZERO,
                },
            )
            bucket["total"] += counted_amount(row_kind, row["alloc_amount"])

    return {
        "currency": currency,
        "total_in": total_in,
        "total_out": total_out,
        "total_saving": total_saving,
        "net": total_in - total_out - total_saving,
        "by_category": sorted(by_category.values(), key=lambda b: b["category_name"] or ""),
        "reconciled_no_category_total": reconciled_no_category_total,
        "unreconciled_total": unreconciled_total,
    }


async def get_report(pool: asyncpg.Pool, filters: ReportFilters) -> dict:
    """GET /reports' own data (ab-82/83/127) - fetches the shared row set
    and aggregates it in one pass."""
    rows = await fetch_report_rows(pool, filters)
    return build_report(rows, currency=filters.currency)


async def complete_category_breakdown(
    pool: asyncpg.Pool, *, user_id: UUID, category_type: str, breakdown: list[dict],
) -> list[dict]:
    categories = await pool.fetch("""
        SELECT id AS category_id, name AS category_name, type AS category_type, entry_type
        FROM categories
        WHERE user_id = $1 AND type = $2
        ORDER BY name, id
    """, user_id, category_type)
    totals = {item["category_id"]: item["total"] for item in breakdown}
    return [{**category, "total": totals.get(category["category_id"], ZERO)} for category in categories]


async def get_category_summary(pool: asyncpg.Pool, filters: ReportFilters, *, category_type: str) -> list[dict]:
    report = await get_report(pool, filters)
    return await complete_category_breakdown(
        pool, user_id=filters.user_id, category_type=category_type, breakdown=report["by_category"],
    )


def build_csv_rows(rows: list[dict]) -> list[dict]:
    """One row per TRANSACTION (not allocation) for the CSV export
    (ab-84), built from the exact same rows GET /reports aggregates -
    a transaction with several category splits comma-joins their names;
    one with only a transfer-shaped split or no allocation at all shows
    an em dash in the category column.
    """
    csv_rows = []
    for alloc_rows in _group_by_transaction(rows).values():
        first = alloc_rows[0]
        principal = debt_principal(alloc_rows)
        cash_amount = first["txn_amount"] - principal
        if transaction_kind(alloc_rows) == "borrowed" or (principal and not cash_amount):
            continue
        category_names = [
            # ab-286: a refund reads "Refund · Groceries".
            f"Refund · {row['category_name']}" if kind_of_row(row) == "refund" else row["category_name"]
            for row in alloc_rows
            if row["category_id"] is not None and kind_of_row(row) not in ("borrowed", "transfer")
        ]
        csv_rows.append(
            {
                "txn_date": first["txn_date"],
                "account_nickname": first["account_nickname"],
                "direction": first["direction"],
                "amount": cash_amount,
                "currency": first["txn_currency"],
                "categories": ", ".join(category_names) if category_names else "—",
                "counterparty": first["counterparty"] or "",
                "description": first["description"] or "",
            }
        )
    return csv_rows


async def get_report_csv_rows(pool: asyncpg.Pool, filters: ReportFilters) -> list[dict]:
    """The CSV export's own data (ab-84) - same underlying rows as
    GET /reports, shaped per-transaction instead of aggregated."""
    rows = await fetch_report_rows(pool, filters)
    return build_csv_rows(rows)


async def fetch_account_summary_rows(
    pool: asyncpg.Pool, *, user_id: UUID, account_id: UUID | None,
    from_date: date | None = None, to_date: date | None = None,
) -> list[dict]:
    """One row per (account, transaction, allocation) triple backing
    Account Summary (ab-150, GET /reports/accounts) - LEFT JOINed all the
    way so an account with zero transactions, or a transaction with zero
    allocations, still appears once with the missing side's columns
    NULL. Date bounds filter transactions in the join so an account
    without activity in the selected window still appears.

    2026-10-02 feedback: money_in/money_out must reflect what we actually
    RECONCILED, not a transaction's raw amount - we only know what the
    user did with the portion of a transaction they allocated, not with
    whatever's left unreconciled, so this now joins allocations (the same
    way fetch_report_rows does) rather than aggregating transactions.amount
    directly.
    """
    rows = await pool.fetch(
        f"""
        SELECT
            a.id AS account_id,
            a.nickname AS account_nickname,
            t.id AS transaction_id,
            t.direction,
            al.id AS allocation_id, al.loan_role,
            al.amount AS alloc_amount,
            al.transfer_reason_id,
            al.category_id,
            c.type AS category_type,
            c.entry_type AS category_entry_type,
            {effective_handling_sql()} AS handled_as,
            t.transfer_group_id,
            sl.role AS sub_ledger_role,
            a.account_type,
            src_acc.account_type AS source_account_type,
            src_sl.role AS source_sub_ledger_role
        FROM accounts a
        LEFT JOIN (transactions t LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id)
            ON t.account_id = a.id AND {CASH_SUB_LEDGER_SQL}
              AND ($3::date IS NULL OR t.txn_date >= $3)
              AND ($4::date IS NULL OR t.txn_date <= $4)
        LEFT JOIN allocations al ON al.transaction_id = t.id
        LEFT JOIN categories c ON c.id = al.category_id
        LEFT JOIN accounts src_acc ON src_acc.id = al.source_account_id
        LEFT JOIN sub_ledgers src_sl ON src_sl.id = al.source_sub_ledger_id
        WHERE a.user_id = $1 AND a.account_type NOT IN {DEBT_ACCOUNT_TYPES_SQL}
          AND ($2::uuid IS NULL OR a.id = $2)
        ORDER BY a.nickname
        """,
        user_id,
        account_id,
        from_date,
        to_date,
    )
    return [dict(row) for row in rows]


def build_account_summary(rows: list[dict]) -> list[dict]:
    """Pure-Python aggregation over fetch_account_summary_rows' own result
    set (ab-150) - mirrors build_report's own fetch-then-aggregate split
    above. money_in/money_out are each account's own RECONCILED amount
    (the sum of its allocations' own amounts, not each transaction's raw
    amount - 2026-10-02 feedback) by direction, counting only rows with a
    real allocation and EXCLUDING any transfer-shaped one, same
    "allocations are the reconciled amount, transfers aren't real income/
    expense" convention build_report's by_category/reconciled_no_category_
    total already use. An account has exactly one currency, so there's no
    cross-currency rollup to do here, unlike build_report.
    """
    summary: dict[UUID, dict] = {}
    for row in rows:
        bucket = summary.setdefault(
            row["account_id"],
            {
                "account_id": row["account_id"],
                "account_nickname": row["account_nickname"],
                "money_in": ZERO,
                "money_out": ZERO,
                "saving": ZERO,
            },
        )
        if row["allocation_id"] is None:
            continue
        # ab-287: where the allocation counts (app.services.row_kind) -
        # transfers and borrowed money count nowhere; saving is neither
        # income nor spending (ab-259).
        kind = kind_of_row(row)
        bucket_name = BUCKET[kind]
        if kind == "transfer":
            # ab-293: neither income nor spending, but a move into or out
            # of savings counts there.
            bucket["saving"] += allocation_transfer_saving(row)
        elif bucket_name == "saving":
            bucket["saving"] += saved_amount(
                handled_as=row.get("handled_as"), direction=row["direction"],
                sub_ledger_role=row.get("sub_ledger_role"), amount=row["alloc_amount"],
            )
        elif bucket_name == "in":
            bucket["money_in"] += row["alloc_amount"]
        elif bucket_name == "out":
            bucket["money_out"] += counted_amount(kind, row["alloc_amount"])

    return sorted(summary.values(), key=lambda b: b["account_nickname"])


async def get_account_summary(
    pool: asyncpg.Pool, *, user_id: UUID, account_id: UUID | None,
    from_date: date | None = None, to_date: date | None = None,
) -> list[dict]:
    """Account Summary's own data (ab-150) - fetches the shared row set
    and aggregates it in one pass, same convention as get_report above."""
    rows = await fetch_account_summary_rows(
        pool, user_id=user_id, account_id=account_id, from_date=from_date, to_date=to_date,
    )
    return build_account_summary(rows)


async def fetch_budget_plan_rows(pool: asyncpg.Pool, *, user_id: UUID) -> list[dict]:
    """Every one of the user's budget plans (ab-152, GET
    /reports/budget-plans/export.csv|.pdf) - unfiltered by window, same
    "fetch everything, then filter/aggregate in pure Python" split as
    fetch_report_rows/build_report and fetch_account_summary_rows/
    build_account_summary above. Keeping the window-overlap filter
    (filter_budget_plans_by_window below) in pure Python rather than the
    WHERE clause is what makes it directly unit-testable against
    hand-built plan dicts, the same way build_report's own filtering
    logic is.
    """
    rows = await pool.fetch(
        """
        SELECT id, name, starts_at, ends_at, total_cap, currency
        FROM budget_plans
        WHERE user_id = $1
        ORDER BY starts_at DESC
        """,
        user_id,
    )
    return [dict(row) for row in rows]


def filter_budget_plans_by_window(
    plans: list[dict], *, from_date: date | None, to_date: date | None
) -> list[dict]:
    """The Budget Plans export's own window-overlap filter (ab-152) - a
    plan is kept when its window OVERLAPS [from_date, to_date], not just
    when it STARTS inside that range (ab-151's frontend already expects
    this overlap semantic for the same report; this is the backend doing
    the same filtering itself rather than the frontend fetching
    everything unfiltered). Both bounds are optional - omitting one
    leaves that side unbounded, same optional-filter convention as every
    other /reports filter.

    starts_at::date <= to_date AND ends_at::date >= from_date - the
    standard two-interval-overlap test, so a plan that starts BEFORE
    from_date but ends INSIDE the range is still kept (its ends_at is >=
    from_date and its starts_at is always <= to_date in that case), same
    as a plan that starts inside the range but ends after to_date, or
    one entirely inside it.
    """
    return [
        plan
        for plan in plans
        if (to_date is None or plan["starts_at"].date() <= to_date)
        and (from_date is None or plan["ends_at"].date() >= from_date)
    ]


async def get_budget_plans_report(
    pool: asyncpg.Pool, *, user_id: UUID, from_date: date | None, to_date: date | None
) -> list[dict]:
    rows = await pool.fetch(f"""
        WITH plans AS (
            SELECT id, user_id, currency, {plan_start_day()} AS first_day, {plan_end_day()} AS last_day
            FROM money_plans
            WHERE user_id = $1 AND status <> 'archived'
              AND ($2::date IS NULL OR {plan_end_day()} >= $2)
              AND ($3::date IS NULL OR {plan_start_day()} <= $3)
        ), planned AS (
            SELECT e.plan_id,
                   SUM(e.amount * e.occurrences) FILTER (WHERE e.kind = 'income') AS money_in,
                   SUM(e.amount * e.occurrences) FILTER (WHERE e.kind = 'expense') AS money_out
            FROM plans p JOIN money_plan_entries e ON e.plan_id = p.id
            GROUP BY e.plan_id
        ), actual AS (
            SELECT e.plan_id,
                   SUM(a.original_amount) FILTER (WHERE t.direction = 'in') AS money_in,
                   SUM(a.original_amount) FILTER (WHERE t.direction = 'out') AS money_out
            FROM plans p JOIN money_plan_entries e ON e.plan_id = p.id
            JOIN allocations a ON a.money_plan_entry_id = e.id
            JOIN transactions t ON t.id = a.transaction_id AND t.currency = p.currency
            JOIN accounts acc ON acc.id = t.account_id AND acc.user_id = p.user_id
            WHERE t.txn_date BETWEEN p.first_day AND p.last_day
            GROUP BY e.plan_id
        )
        SELECT p.id, p.first_day, p.last_day, p.currency,
               COALESCE(planned.money_in, 0.00) AS planned_money_in,
               COALESCE(planned.money_out, 0.00) AS planned_money_out,
               COALESCE(actual.money_in, 0.00) AS actual_money_in,
               COALESCE(actual.money_out, 0.00) AS actual_money_out
        FROM plans p
        LEFT JOIN planned ON planned.plan_id = p.id
        LEFT JOIN actual ON actual.plan_id = p.id
        ORDER BY p.first_day DESC, p.last_day DESC, p.id
    """, user_id, from_date, to_date)
    return [dict(row) for row in rows]


def _place(account_name: str | None, sub_ledger_name: str | None) -> str:
    return f"{account_name} / {sub_ledger_name}" if sub_ledger_name else (account_name or "—")


def _other_side(row: dict) -> tuple[str, UUID | None]:
    """Where the money went to (or came from): the matched row on another
    of the user's accounts or sub-ledgers, else what the allocation names."""
    if row["other_id"] is not None and row["other_account_name"] is not None:
        return _place(row["other_account_name"], row["other_sub_ledger_name"]), row["other_account_id"]
    if row["source_account_id"] is not None and row["source_account_id"] != row["account_id"]:
        return row["source_account_nickname"], row["source_account_id"]
    if row["source_sub_ledger_id"] is not None:
        return (_place(row["source_sub_ledger_account_nickname"], row["source_sub_ledger_name"]),
                row["source_sub_ledger_account_id"])
    if row["source_description"]:
        return row["source_description"], None
    return "—", None


def build_funds_transfers(rows: list[dict], *, account_id: UUID | None = None) -> list[dict]:
    """Funds transfers report (ab-291): one row per transfer, From -> To by
    direction. When both sides of a matched pair were uploaded and filed as
    transfers, only the money-out side is listed. account_id keeps
    transfers with that account on either side. rows: newest first."""
    listed = {r["transaction_id"] for r in rows}
    out = []
    for r in rows:
        partner_listed = r["other_id"] is not None and r["other_is_transfer"] and r["other_id"] in listed
        if partner_listed and (r["direction"] == "in" or (r["other_direction"] == r["direction"]
                                                          and str(r["other_id"]) < str(r["transaction_id"]))):
            continue  # the other side's row lists this transfer
        own = _place(r["account_name"], r["sub_ledger_name"])
        other, other_account_id = _other_side(r)
        if r["direction"] == "out":
            from_label, from_id, to_label, to_id = own, r["account_id"], other, other_account_id
        else:
            from_label, from_id, to_label, to_id = other, other_account_id, own, r["account_id"]
        if account_id is not None and account_id not in (from_id, to_id):
            continue
        out.append({
            "id": r["id"],
            # ab-340: "Add account" on a "—" side edits this transaction.
            "transaction_id": r["transaction_id"],
            "date": r["date"],
            "from_label": from_label,
            "from_account_id": from_id,
            "to_label": to_label,
            "to_account_id": to_id,
            # The detail ("Moved to your Ordinary Deposit"), else the reason;
            # ab-288: the user's note after it ("Other · School trip").
            "reason": _with_note(r["handled_reason"] or r["transfer_reason_name"], r.get("note")),
            "amount": r["amount"],
            "currency": r["currency"],
        })
    return out


def funds_transfer_totals(items: list[dict]) -> list[dict]:
    """Per account and currency: sent out and received in, across the
    listed transfers. Only the user's own accounts are totalled."""
    totals: dict[tuple, dict] = {}
    for item in items:
        for side, field in (("from", "sent"), ("to", "received")):
            acc = item[f"{side}_account_id"]
            if acc is None:
                continue
            name = item[f"{side}_label"].split(" / ")[0]
            t = totals.setdefault((acc, item["currency"]), {
                "account_id": acc, "account_name": name, "currency": item["currency"],
                "sent": Decimal("0"), "received": Decimal("0"),
            })
            t[field] += Decimal(str(item["amount"]))
    return sorted(totals.values(), key=lambda t: (t["account_name"].lower(), t["currency"]))


async def get_transfers(
    pool: asyncpg.Pool,
    *,
    user_id: UUID,
    account_id: UUID | None,
    from_date: date | None,
    to_date: date | None,
) -> list[dict]:
    """Funds transfers (ab-150, reworked in ab-291; GET /reports/transfers):
    every transfer-shaped allocation on the user's own accounts, with the
    matched row on the other side when the two are linked
    (transfer_group_id), shaped by build_funds_transfers. Newest first.
    from/to filter transactions.txn_date. The other side is only read from
    the same user's accounts."""
    rows = await pool.fetch(
        f"""
        SELECT
            al.id, al.amount, al.currency,
            al.source_account_id, sa.nickname AS source_account_nickname,
            al.source_sub_ledger_id, ssl.name AS source_sub_ledger_name,
            ssl.account_id AS source_sub_ledger_account_id,
            ssl_acc.nickname AS source_sub_ledger_account_nickname,
            al.source_description,
            tr.name AS transfer_reason_name, al.note,
            t.id AS transaction_id, t.direction, t.txn_date AS date, t.handled_reason,
            t.account_id, acc.nickname AS account_name, sl.name AS sub_ledger_name,
            o.id AS other_id, o.direction AS other_direction, o.account_id AS other_account_id,
            oacc.nickname AS other_account_name, osl.name AS other_sub_ledger_name,
            EXISTS (
                SELECT 1 FROM allocations oal
                WHERE oal.transaction_id = o.id AND {is_transfer_allocation_sql("oal")}
            ) AS other_is_transfer
        FROM allocations al
        JOIN transactions t ON t.id = al.transaction_id
        JOIN accounts acc ON acc.id = t.account_id
        LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id
        LEFT JOIN transfer_reasons tr ON tr.id = al.transfer_reason_id
        LEFT JOIN accounts sa ON sa.id = al.source_account_id AND sa.user_id = $1
        LEFT JOIN sub_ledgers ssl ON ssl.id = al.source_sub_ledger_id
        LEFT JOIN accounts ssl_acc ON ssl_acc.id = ssl.account_id AND ssl_acc.user_id = $1
        LEFT JOIN LATERAL (
            SELECT o.id, o.direction, o.account_id, o.sub_ledger_id
            FROM transactions o
            JOIN accounts oa ON oa.id = o.account_id AND oa.user_id = $1
            WHERE t.transfer_group_id IS NOT NULL AND o.transfer_group_id = t.transfer_group_id AND o.id <> t.id
            ORDER BY o.id
            LIMIT 1
        ) o ON TRUE
        LEFT JOIN accounts oacc ON oacc.id = o.account_id
        LEFT JOIN sub_ledgers osl ON osl.id = o.sub_ledger_id
        WHERE acc.user_id = $1 AND acc.account_type NOT IN {DEBT_ACCOUNT_TYPES_SQL} AND {CASH_SUB_LEDGER_SQL}
          AND {is_transfer_allocation_sql("al")}
          AND ($2::date IS NULL OR t.txn_date >= $2)
          AND ($3::date IS NULL OR t.txn_date <= $3)
        ORDER BY t.txn_date DESC, al.created_at DESC, al.id
        """,
        user_id,
        from_date,
        to_date,
    )
    return build_funds_transfers([dict(r) for r in rows], account_id=account_id)


async def fetch_transaction_statement_rows(pool: asyncpg.Pool, *, user_id: UUID, account_id: UUID) -> list[dict]:
    """Every transaction ON ONE ACCOUNT, oldest first (2026-10-02's
    Transaction Statement report) - unlike every other /reports query,
    this is scoped to exactly one account_id (a running balance is a
    single-account concept; it has no cross-account meaning), so there's
    no optional-filter branching here - the caller (the router) has
    already confirmed account_id belongs to user_id.

    allocated_total is the same per-transaction "how much of this has
    been reconciled" figure get_transaction/list_transactions already
    compute (SUM of each allocation's own-currency original_amount) -
    reused here by build_transaction_statement below to derive each row's
    reconciled/unreconciled status, same >= comparison convention as
    list_transactions' own status derivation and accounts.py's
    unreconciled_count (2-state: "fully reconciled" vs. not, "partial"
    folded into "not" - matching the Accounts list page's own filter,
    not the Transactions list page's separate 3-state one).

    category_names/category_ids/transfer_names (2026-10-02's Reconciled
    Category column + filter) are each a deduped array of every category/
    transfer-reason this transaction's own allocations touch - a
    transaction can be split across several categories, so this stays
    one row per TRANSACTION (not one per allocation, which would need a
    separate group-by step every caller would have to redo) by
    aggregating with array_agg(DISTINCT ...) in its own LATERAL, the same
    "aggregate once in SQL" choice as allocated_total's own LATERAL.

    txn_date ASC, created_at ASC (oldest first) - a running balance only
    reads correctly top-to-bottom in chronological order, the reverse of
    every other /reports query's newest-first convention.
    """
    rows = await pool.fetch(
        """
        SELECT
            t.id AS transaction_id,
            t.txn_date,
            t.amount AS txn_amount,
            t.direction,
            t.description,
            t.counterparty,
            t.balance_after,
            COALESCE(alloc.total, 0) AS allocated_total,
            COALESCE(alloc.has_no_category, false) AND t.handled_as IS NULL AS has_no_category,
            COALESCE(cat.names, ARRAY[]::text[]) AS category_names,
            COALESCE(cat.ids, ARRAY[]::uuid[]) AS category_ids,
            COALESCE(xfer.names, ARRAY[]::text[]) AS transfer_names,
            COALESCE(notes.items, ARRAY[]::text[]) AS notes
        FROM transactions t
        JOIN accounts a ON a.id = t.account_id
        LEFT JOIN LATERAL (
            SELECT SUM(al.original_amount) AS total,
                   bool_or(al.category_id IS NULL AND al.transfer_reason_id IS NULL) AS has_no_category
            FROM allocations al WHERE al.transaction_id = t.id
        ) alloc ON true
        LEFT JOIN LATERAL (
            SELECT
                array_agg(DISTINCT c.name ORDER BY c.name) AS names,
                array_agg(DISTINCT al.category_id) AS ids
            FROM allocations al
            JOIN categories c ON c.id = al.category_id
            WHERE al.transaction_id = t.id AND al.category_id IS NOT NULL
        ) cat ON true
        LEFT JOIN LATERAL (
            SELECT array_agg(DISTINCT tr.name ORDER BY tr.name) AS names
            FROM allocations al
            JOIN transfer_reasons tr ON tr.id = al.transfer_reason_id
            WHERE al.transaction_id = t.id AND {IS_TRANSFER}
        ) xfer ON true
        -- ab-288: the user's own words for the row ("Other" + a note).
        LEFT JOIN LATERAL (
            SELECT array_agg(DISTINCT al.note ORDER BY al.note) AS items
            FROM allocations al
            WHERE al.transaction_id = t.id AND al.note IS NOT NULL AND al.note <> ''
        ) notes ON true
        WHERE a.user_id = $1 AND t.account_id = $2
        ORDER BY t.txn_date ASC, t.created_at ASC
        """.replace("{IS_TRANSFER}", is_transfer_allocation_sql("al")),
        user_id,
        account_id,
    )
    return [dict(row) for row in rows]


def _signed_amount(row: dict) -> Decimal:
    return row["txn_amount"] if row["direction"] == "in" else -row["txn_amount"]


def _reconciled_category(row: dict) -> str | None:
    """"Reconciled Category" column (2026-10-02) - only set once a
    transaction is actually reconciled (matching the "value only if
    reconciled" ask), joining every category AND transfer-reason name its
    allocations touch. A reconciled transaction with neither (ab-124's
    "reconciled, no category" state) reads "No category" rather than
    blank, so it's visibly distinct from an unreconciled one (which is
    None here, rendered as blank)."""
    if row["status"] != "reconciled":
        return None
    labels = [*row["category_names"], *row["transfer_names"]]
    # ab-288: the user's notes follow ("Other · School trip").
    return _with_note(", ".join(labels) if labels else "No category", "; ".join(row.get("notes") or []))


def _with_note(label: str | None, note: str | None) -> str | None:
    """A category / reason followed by the user's note, when there is one
    (ab-288: "Other · School trip")."""
    note = (note or "").strip()
    if not note:
        return label
    return f"{label} · {note}" if label else note


def build_transaction_statement(
    rows: list[dict],
    *,
    from_date: date | None,
    to_date: date | None,
    status_filter: str | None,
    category_id: UUID | None = None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict:
    """Pure-Python aggregation over fetch_transaction_statement_rows' own
    result set (2026-10-02's Transaction Statement report) - every
    transaction mixes two sources (a bank statement's own balance_after,
    only known for 'statement' rows, vs. a manual entry's unknown one), so
    the Balance column is COMPUTED by replaying each row's own credit/
    debit in chronological order, anchored to whichever row has the
    earliest known balance_after, rather than ever trusting a stored
    balance_after directly. This is the one place in the codebase that
    computes a derived running balance (every other balance figure here -
    accounts.py's own account.balance - just reads the latest transaction's
    stored balance_after) - deliberately so, per product feedback: a
    manual entry changes the balance the same way a statement-sourced one
    does.

    Algorithm: find the earliest row with a non-null balance_after (the
    "anchor"). Back-calculate the TRUE balance immediately before the
    account's very first transaction ever (position 0) by undoing the
    anchor's own delta, then undoing every delta between position 0 and
    the anchor. From that one true starting point, a single forward pass
    assigns every row (including any before the anchor, and every manual
    one) its own computed post-transaction balance. If NO row has a known
    balance_after at all (an all-manual account, never uploaded a
    statement), there's no anchor and nothing is computable - every
    balance is None ("—" to the caller), matching "the b/f row only
    appears if we've uploaded a statement."

    Filtering (from_date/to_date/status_filter/category_id) only controls
    which rows are DISPLAYED - the balance itself is computed from the
    account's FULL, unfiltered history, since a hidden transaction
    (outside the date window, the wrong reconciliation status, or
    reconciled under a different category) still really moved the
    account's balance. opening_balance is therefore the true computed
    balance immediately before the first DISPLAYED row, not simply
    from_date's own boundary. category_id matches a transaction whose
    allocations touch that category at all (category_ids, from
    fetch_transaction_statement_rows) - never a transfer reason, which
    this filter doesn't cover.

    page/page_size (optional, both or neither): slices the OUTPUT rows
    list only, for a caller that lazy-loads (ab-? Account Statement
    drawer) rather than rendering/exporting the whole filtered range at
    once (every existing caller - the Transaction Statement report and
    its CSV/PDF export - omits them and gets every displayed row, same
    as before). total_credit/total_debit/closing_balance still reflect
    the FULL filtered range regardless of paging, since those are
    report-wide totals, not per-page ones.
    """
    anchor_index = next((i for i, row in enumerate(rows) if row["balance_after"] is not None), None)

    if anchor_index is not None:
        anchor = rows[anchor_index]
        balance_before_anchor = anchor["balance_after"] - _signed_amount(anchor)
        cumulative_before_anchor = sum((_signed_amount(row) for row in rows[:anchor_index]), ZERO)
        starting_balance: Decimal | None = balance_before_anchor - cumulative_before_anchor
    else:
        starting_balance = None

    computed = []
    running = starting_balance
    for row in rows:
        if running is not None:
            running = running + _signed_amount(row)
        status = "reconciled" if row["allocated_total"] >= row["txn_amount"] else "unreconciled"
        enriched = {**row, "balance": running, "status": status}
        enriched["reconciled_category"] = _reconciled_category(enriched)
        computed.append(enriched)

    def _matches(row: dict) -> bool:
        if from_date is not None and row["txn_date"] < from_date:
            return False
        if to_date is not None and row["txn_date"] > to_date:
            return False
        if status_filter is not None and row["status"] != status_filter:
            return False
        if category_id is not None and category_id not in row["category_ids"]:
            return False
        return True

    displayed = [row for row in computed if _matches(row)]

    opening_balance = starting_balance
    if displayed:
        first_id = displayed[0]["transaction_id"]
        first_index = next(i for i, row in enumerate(computed) if row["transaction_id"] == first_id)
        if first_index > 0:
            opening_balance = computed[first_index - 1]["balance"]

    total_credit = sum((row["txn_amount"] for row in displayed if row["direction"] == "in"), ZERO)
    total_debit = sum((row["txn_amount"] for row in displayed if row["direction"] == "out"), ZERO)
    closing_balance = displayed[-1]["balance"] if displayed else opening_balance

    paged = displayed
    if page is not None and page_size is not None:
        start = (page - 1) * page_size
        paged = displayed[start : start + page_size]

    return {
        "opening_balance": opening_balance,
        "rows": [
            {
                "id": row["transaction_id"],
                # 2026-10-02 feedback: when neither the bank nor the user
                # gave this transaction any text, name it by its own
                # nature ("Money In"/"Money Out") rather than a bare "—",
                # which told the viewer nothing.
                "description": row["description"]
                or row["counterparty"]
                or ("Money In" if row["direction"] == "in" else "Money Out"),
                "date": row["txn_date"],
                "balance": row["balance"],
                "credit": row["txn_amount"] if row["direction"] == "in" else None,
                "debit": row["txn_amount"] if row["direction"] == "out" else None,
                "status": row["status"],
                "reconciled_category": row["reconciled_category"],
                "category_names": row["category_names"],
                "transfer_names": row["transfer_names"],
                "has_no_category": row.get("has_no_category", False),
                "partly_allocated": 0 < row["allocated_total"] < row["txn_amount"],
            }
            for row in paged
        ],
        "total": len(displayed),
        "total_credit": total_credit,
        "total_debit": total_debit,
        "closing_balance": closing_balance,
    }


async def get_transaction_statement(
    pool: asyncpg.Pool,
    *,
    user_id: UUID,
    account_id: UUID,
    from_date: date | None,
    to_date: date | None,
    status_filter: str | None,
    category_id: UUID | None = None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict:
    """Transaction Statement's own data (2026-10-02) - fetches one
    account's full transaction history and aggregates it in one pass,
    same convention as every other get_*/build_* pair above."""
    rows = await fetch_transaction_statement_rows(pool, user_id=user_id, account_id=account_id)
    return build_transaction_statement(
        rows,
        from_date=from_date,
        to_date=to_date,
        status_filter=status_filter,
        category_id=category_id,
        page=page,
        page_size=page_size,
    )
