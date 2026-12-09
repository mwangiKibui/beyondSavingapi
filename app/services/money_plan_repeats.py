import asyncio
import logging
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import asyncpg

from app.repositories.money_plans import _copy_plan_entries
from app.services.phone_contacts import sms_recipient

logger = logging.getLogger(__name__)
NAIROBI = ZoneInfo("Africa/Nairobi")
SCAN_INTERVAL_SECONDS = 60
SCAN_BATCH_SIZE = 25


def _after_calendar_months(day: date, months: int) -> date:
    year, month_index = divmod(day.year * 12 + day.month - 1 + months, 12)
    month = month_index + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def next_plan_dates(period: str, starts_at: datetime, ends_at: datetime) -> tuple[datetime, datetime]:
    source_first = starts_at.astimezone(NAIROBI).date()
    # A midnight end is exclusive. Historical plans can also end during the last day.
    source_last = (ends_at - timedelta(microseconds=1)).astimezone(NAIROBI).date()
    first = source_last + timedelta(days=1)
    if period == "monthly":
        end = _after_calendar_months(first, 1)
    elif period == "annual":
        end = _after_calendar_months(first, 12)
    else:
        days = {"daily": 1, "weekly": 7}.get(period, (first - source_first).days)
        end = first + timedelta(days=days)
    return datetime.combine(first, time.min, NAIROBI), datetime.combine(end, time.min, NAIROBI)


async def _repeat_plan(pool: asyncpg.Pool, plan_id: UUID, cutoff: datetime) -> None:
    async with pool.acquire() as conn, conn.transaction():
        # Entry writes take the same parent lock. Holding it through the
        # copy keeps edits, repeat preferences, and worker retries consistent.
        source = await conn.fetchrow("""
            SELECT user_id, period, starts_at, ends_at
            FROM money_plans
            WHERE id = $1 AND ends_at <= $2 AND repeat_after_end AND repeat_generated_at IS NULL AND status <> 'archived'
            FOR UPDATE SKIP LOCKED
        """, plan_id, cutoff)
        if source is None:
            return

        starts_at, ends_at = next_plan_dates(source["period"], source["starts_at"], source["ends_at"])
        sms_enabled = bool(await sms_recipient(conn, source["user_id"]))
        target = await conn.fetchval("""
            INSERT INTO money_plans (
                user_id, name, period, starts_at, ends_at, currency, repeat_after_end, repeated_from_plan_id,
                alert_category_ids, alert_templates, alert_threshold, alert_level_templates
            )
            SELECT user_id, name, period, $2, $3, currency, TRUE, id,
                   alert_category_ids, CASE WHEN $4 THEN alert_templates ELSE alert_templates - 'sms' END,
                   alert_threshold, CASE WHEN $4 THEN alert_level_templates ELSE alert_level_templates - 'sms' END
            FROM money_plans WHERE id = $1
            ON CONFLICT DO NOTHING
            RETURNING id
        """, plan_id, starts_at, ends_at, sms_enabled)
        # An existing plan for the same window already covers this occurrence.
        if target is not None:
            await _copy_plan_entries(
                conn, user_id=source["user_id"], source_plan_id=plan_id, target_plan_id=target,
                source_starts_at=source["starts_at"], starts_at=starts_at, ends_at=ends_at,
                time_zone=NAIROBI.key, calendar_months=source["period"] in {"monthly", "annual"},
            )
        await conn.execute("UPDATE money_plans SET repeat_generated_at = now() WHERE id = $1", plan_id)


async def create_due_money_plans(
    pool: asyncpg.Pool, *, now: datetime | None = None, user_id: UUID | None = None,
) -> None:
    today = (now or datetime.now(NAIROBI)).astimezone(NAIROBI).date()
    cutoff = datetime.combine(today, time.min, NAIROBI)
    # Snapshot the batch before copying so an overdue chain advances at most
    # one period per sweep, including after worker downtime.
    plans = await pool.fetch("""
        SELECT id FROM money_plans
        WHERE ends_at <= $1 AND repeat_after_end AND repeat_generated_at IS NULL AND status <> 'archived'
          AND ($2::uuid IS NULL OR user_id = $2)
        ORDER BY ends_at, id
        LIMIT $3
    """, cutoff, user_id, SCAN_BATCH_SIZE)
    for plan in plans:
        try:
            await _repeat_plan(pool, plan["id"], cutoff)
        except Exception:
            logger.exception("Could not repeat money plan %s", plan["id"])


async def watch_plan_repeats(pool: asyncpg.Pool) -> None:
    while True:
        try:
            await create_due_money_plans(pool)
        except Exception:
            logger.exception("Could not check for money plans to repeat")
        await asyncio.sleep(SCAN_INTERVAL_SECONDS)
