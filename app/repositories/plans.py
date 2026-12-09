"""ab-309: plans, their limits (migration 000035) and the usage counts the
limits are checked against. Every query takes a pool or a connection."""

from datetime import datetime
from uuid import UUID

from app.services.pricing_features import PRICING_FEATURE_BY_KEY


async def get_plan_limit(conn, *, user_id: UUID, key: str) -> int | None:
    """The user's plan's value for a limit. None = unlimited: a NULL value,
    or no row for that key on the plan."""
    return await conn.fetchval(
        """
        SELECT pl.value
        FROM users u
        JOIN plan_limits pl ON pl.plan_id = u.plan_id AND pl.limit_key = $2
        WHERE u.id = $1
        """,
        user_id,
        key,
    )


async def count_imports_reached_allocation(conn, *, user_id: UUID, start: datetime, end: datetime) -> int:
    """Imports uploaded in [start, end) that reached the Allocation step.

    "Reached Allocation" in data = status 'parsed' AND the upload added at
    least one row (a transaction whose import_id is this import). That
    leaves out: pending (not read yet), failed (and awaiting_support once
    it exists - any status other than parsed), and "Already uploaded"
    (parsed, but every row was already recorded by an earlier upload, so it
    added 0 - same rule as the list's added_count, ab-297)."""
    return await conn.fetchval(
        """
        SELECT COUNT(*)
        FROM statement_imports si
        JOIN accounts a ON a.id = si.account_id
        WHERE a.user_id = $1
          AND si.created_at >= $2 AND si.created_at < $3
          AND si.status = 'parsed'
          AND EXISTS (SELECT 1 FROM transactions t WHERE t.import_id = si.id)
        """,
        user_id,
        start,
        end,
    )


async def count_active_accounts(conn, *, user_id: UUID) -> int:
    """Deactivated accounts don't count towards accounts_max."""
    return await conn.fetchval(
        "SELECT COUNT(*) FROM accounts WHERE user_id = $1 AND is_active = true",
        user_id,
    )


async def list_plans_with_limits(conn, *, plan_id: UUID | None = None) -> list[dict]:
    rows = await conn.fetch(
        """
        SELECT p.id, p.key, p.name, p.status, p.pricing_model, p.monthly_sms, p.monthly_email,
               pl.limit_key, pl.value
        FROM plans p
        LEFT JOIN plan_limits pl ON pl.plan_id = p.id
        WHERE $1::uuid IS NULL OR p.id = $1
        ORDER BY p.created_at, p.key, pl.limit_key
        """,
        plan_id,
    )
    plans: dict[UUID, dict] = {}
    for r in rows:
        plan = plans.get(r["id"])
        if plan is None:
            plan = {key: r[key] for key in r.keys() if key not in ("limit_key", "value")}
            plan.update(monthly_price_minor=None, yearly_price_minor=None, features=[], pricing_items=[])
            plan["limits"] = []
            plans[r["id"]] = plan
        if r["limit_key"] is not None:
            plan["limits"].append({"limit_key": r["limit_key"], "value": r["value"]})
    if plans:
        prices = await conn.fetch(
            """
            SELECT plan_id, item_key, item_name, unit_label, billing_interval, amount_minor
            FROM plan_prices WHERE retired_at IS NULL AND plan_id = ANY($1::uuid[])
            ORDER BY item_key, billing_interval
            """,
            list(plans),
        )
        items_by_plan: dict[UUID, dict[str, dict]] = {plan_id: {} for plan_id in plans}
        for price in prices:
            plan = plans[price["plan_id"]]
            if price["item_key"] is None:
                field = "monthly_price_minor" if price["billing_interval"] == "month" else "yearly_price_minor"
                plan[field] = price["amount_minor"]
                continue
            item = items_by_plan[price["plan_id"]].setdefault(price["item_key"], {
                "key": price["item_key"], "name": price["item_name"], "unit_label": price["unit_label"],
                "monthly_price_minor": None, "yearly_price_minor": None, "unit_price_minor": None,
            })
            if price["unit_label"] is not None:
                item["unit_price_minor"] = price["amount_minor"]
            else:
                field = "monthly_price_minor" if price["billing_interval"] == "month" else "yearly_price_minor"
                item[field] = price["amount_minor"]
        for plan_id, items in items_by_plan.items():
            plans[plan_id]["pricing_items"] = sorted(items.values(), key=lambda item: (item["name"].casefold(), item["key"]))
        feature_rows = await conn.fetch(
            "SELECT plan_id, feature_key FROM plan_features WHERE plan_id = ANY($1::uuid[]) ORDER BY feature_key",
            list(plans),
        )
        for row in feature_rows:
            feature = PRICING_FEATURE_BY_KEY.get(row["feature_key"])
            if feature:
                plans[row["plan_id"]]["features"].append(feature)
    return list(plans.values())


async def plan_exists(conn, *, plan_id: UUID) -> bool:
    return await conn.fetchval("SELECT EXISTS (SELECT 1 FROM plans WHERE id = $1)", plan_id)


async def update_plan_limit(conn, *, plan_id: UUID, limit_key: str, value: int | None) -> dict | None:
    """Only an existing row is updated - None when the plan has no such
    limit."""
    row = await conn.fetchrow(
        """
        UPDATE plan_limits SET value = $3, updated_at = now()
        WHERE plan_id = $1 AND limit_key = $2
        RETURNING limit_key, value
        """,
        plan_id,
        limit_key,
        value,
    )
    return dict(row) if row else None


async def create_pricing_plan(conn, *, key: str, name: str, limit_keys: tuple[str, ...]) -> UUID:
    plan_id = await conn.fetchval("INSERT INTO plans (key, name) VALUES ($1, $2) RETURNING id", key, name)
    await conn.execute(
        """
        INSERT INTO plan_limits (plan_id, limit_key)
        SELECT $1, limit_key FROM unnest($2::text[]) AS keys(limit_key)
        """,
        plan_id, limit_keys,
    )
    return plan_id


async def lock_pricing_plan(conn, *, plan_id: UUID) -> str | None:
    return await conn.fetchval("SELECT key FROM plans WHERE id = $1 FOR UPDATE", plan_id)


async def save_pricing_plan(
    conn, *, plan_id: UUID, name: str, status: str, pricing_model: str, monthly_sms: int, monthly_email: int,
    monthly_price_minor: int | None, yearly_price_minor: int | None, feature_keys: list[str], pricing_items: list[dict],
) -> dict:
    if status == "published":
        await conn.execute(
            "UPDATE plans SET status = 'archived' WHERE status = 'published' AND id <> $1",
            plan_id,
        )
    await conn.execute(
        "UPDATE plans SET name = $2, status = $3, pricing_model = $4, monthly_sms = $5, monthly_email = $6 WHERE id = $1",
        plan_id, name, status, pricing_model, monthly_sms, monthly_email,
    )
    requested: dict[tuple[str | None, str | None], dict] = {}
    if pricing_model == "subscription":
        for interval, amount in (("month", monthly_price_minor), ("year", yearly_price_minor)):
            if amount is not None:
                requested[(None, interval)] = {"item_key": None, "item_name": None, "unit_label": None,
                                               "billing_interval": interval, "amount_minor": amount}
    else:
        for item in pricing_items:
            requested[(item["key"], None)] = {"item_key": item["key"], "item_name": item["name"],
                "unit_label": item["unit_label"], "billing_interval": None, "amount_minor": item["unit_price_minor"]}

    current_rows = await conn.fetch(
        "SELECT id, item_key, item_name, unit_label, billing_interval, amount_minor "
        "FROM plan_prices WHERE plan_id = $1 AND retired_at IS NULL",
        plan_id,
    )
    current = {}
    for row in current_rows:
        key = (row["item_key"], row["billing_interval"])
        current[key] = row
        desired = requested.get(key)
        if desired is None or any(row[field] != desired[field] for field in ("item_name", "unit_label", "amount_minor")):
            await conn.execute("UPDATE plan_prices SET retired_at = now() WHERE id = $1", row["id"])
            current.pop(key)
    for key, price in requested.items():
        if key not in current:
            await conn.execute(
                """INSERT INTO plan_prices
                   (plan_id, item_key, item_name, unit_label, billing_interval, amount_minor)
                   VALUES ($1, $2, $3, $4, $5, $6)""",
                plan_id, price["item_key"], price["item_name"], price["unit_label"],
                price["billing_interval"], price["amount_minor"],
            )
    await conn.execute("DELETE FROM plan_features WHERE plan_id = $1", plan_id)
    if feature_keys:
        await conn.executemany(
            "INSERT INTO plan_features (plan_id, feature_key) VALUES ($1, $2)",
            [(plan_id, feature_key) for feature_key in feature_keys],
        )
    plans = await list_plans_with_limits(conn, plan_id=plan_id)
    return plans[0]
