import asyncio
import os
from datetime import date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import asyncpg
import pytest

from app.repositories.money_plans import create_money_plan, get_money_plan, list_money_plans, update_money_plan
from app.services.money_plan_repeats import create_due_money_plans, next_plan_dates

NAIROBI = ZoneInfo("Africa/Nairobi")


def midnight(day):
    return datetime.combine(day, datetime.min.time(), tzinfo=NAIROBI)


@pytest.mark.parametrize(
    ("period", "start", "end", "next_end"),
    [
        ("monthly", date(2028, 1, 1), date(2028, 2, 1), date(2028, 3, 1)),
        ("annual", date(2027, 1, 1), date(2028, 1, 1), date(2029, 1, 1)),
        ("weekly", date(2028, 2, 21), date(2028, 2, 28), date(2028, 3, 6)),
        ("daily", date(2028, 2, 28), date(2028, 2, 29), date(2028, 3, 1)),
        ("custom", date(2028, 2, 18), date(2028, 2, 25), date(2028, 3, 3)),
    ],
)
def test_next_plan_dates_keep_the_plan_cadence(period, start, end, next_end):
    assert next_plan_dates(period, midnight(start), midnight(end)) == (midnight(end), midnight(next_end))


def test_next_plan_dates_wait_for_the_end_of_legacy_inclusive_day():
    starts_at = midnight(date(2028, 1, 1))
    ends_at = datetime(2028, 1, 31, 23, 59, 59, tzinfo=NAIROBI)
    assert next_plan_dates("monthly", starts_at, ends_at) == (
        midnight(date(2028, 2, 1)), midnight(date(2028, 3, 1)),
    )


async def test_repeat_worker_copies_entries_and_alerts_once_and_continues():
    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated PostgreSQL database")
    starts_at = midnight(date(2028, 1, 1))
    ends_at = midnight(date(2028, 2, 1))
    async with asyncpg.create_pool(dsn, min_size=1, max_size=4) as pool:
        user = await pool.fetchval("""
            INSERT INTO users (email, first_name, last_name, password_hash)
            VALUES ($1, 'Repeat', 'Test', 'unusable') RETURNING id
        """, f"repeat-{uuid4()}@example.com")
        try:
            plan = await create_money_plan(
                pool, user_id=user, name="Household", period="monthly",
                starts_at=starts_at, ends_at=ends_at, repeat_after_end=True,
            )
            category = await pool.fetchval("""
                INSERT INTO categories (user_id,type,name) VALUES ($1,'expense','Groceries') RETURNING id
            """, user)
            await pool.execute("""
                INSERT INTO money_plan_entries(plan_id,kind,label,amount,category_id,expected_date)
                VALUES ($1,'expense','Groceries',1000,$2,$3)
            """, plan["id"], category, date(2028, 1, 31))
            templates = {"app": {"75": "Grocery warning"}}
            await update_money_plan(pool, user_id=user, plan_id=plan["id"], changes={
                "alert_category_ids": [category], "alert_level_templates": templates,
            })
            await pool.execute("""
                UPDATE money_plans SET started_at=now() WHERE id=$1
            """, plan["id"])
            # Plans that have already started still allow repeat changes.
            updated = await update_money_plan(
                pool, user_id=user, plan_id=plan["id"], changes={"repeat_after_end": True},
            )
            assert updated["repeat_after_end"] is True
            assert (await get_money_plan(pool, user_id=user, plan_id=plan["id"]))["repeat_after_end"] is True

            await create_due_money_plans(pool, now=ends_at - timedelta(microseconds=1), user_id=user)
            assert len(await list_money_plans(pool, user_id=user, status=None)) == 1

            await asyncio.gather(
                create_due_money_plans(pool, now=ends_at, user_id=user),
                create_due_money_plans(pool, now=ends_at, user_id=user),
            )
            await create_due_money_plans(pool, now=ends_at, user_id=user)
            plans = await list_money_plans(pool, user_id=user, status=None)
            assert len(plans) == 2
            copy, source = plans
            assert source["id"] == plan["id"]
            assert copy["id"] != source["id"]
            assert copy["name"] == "Household"
            assert copy["starts_at"] == ends_at
            assert copy["ends_at"] == midnight(date(2028, 3, 1))
            assert copy["repeat_after_end"] is True
            assert copy["repeat_generated_at"] is None
            assert source["repeat_generated_at"] is not None
            assert copy["summary"] == source["summary"]
            detail = await get_money_plan(pool, user_id=user, plan_id=copy["id"])
            assert detail["entries"][0]["expected_date"] == date(2028, 2, 29)
            assert await pool.fetchval("""
                SELECT alert_level_templates -> 'app' ->> '75' FROM money_plans WHERE id=$1
            """, copy["id"]) == templates["app"]["75"]
            assert await pool.fetchval("SELECT alert_category_ids FROM money_plans WHERE id=$1", copy["id"]) == [category]

            await create_due_money_plans(pool, now=copy["ends_at"], user_id=user)
            plans = await list_money_plans(pool, user_id=user, status=None)
            assert len(plans) == 3
            newest = plans[0]
            assert newest["starts_at"] == copy["ends_at"]
            assert newest["repeat_after_end"] is True
            await pool.execute("DELETE FROM money_plans WHERE id=$1", newest["id"])
            await create_due_money_plans(pool, now=copy["ends_at"], user_id=user)
            assert len(await list_money_plans(pool, user_id=user, status=None)) == 2

            await pool.execute("DELETE FROM money_plans WHERE id=$1", copy["id"])
            await create_due_money_plans(pool, now=ends_at, user_id=user)
            assert len(await list_money_plans(pool, user_id=user, status=None)) == 1
        finally:
            await pool.execute("DELETE FROM users WHERE id=$1", user)


async def test_repeat_worker_respects_disabled_and_archived_plans():
    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated PostgreSQL database")
    starts_at = midnight(date(2028, 1, 1))
    ends_at = midnight(date(2028, 2, 1))
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2) as pool:
        user = await pool.fetchval("""
            INSERT INTO users (email, first_name, last_name, password_hash)
            VALUES ($1, 'Repeat', 'Test', 'unusable') RETURNING id
        """, f"repeat-{uuid4()}@example.com")
        try:
            normal = await create_money_plan(
                pool, user_id=user, name="Regular", period="monthly", starts_at=starts_at, ends_at=ends_at,
            )
            archived = await create_money_plan(
                pool, user_id=user, name="Archived", period="monthly",
                starts_at=starts_at + timedelta(days=1), ends_at=ends_at, repeat_after_end=True,
            )
            await pool.execute("UPDATE money_plans SET status='archived' WHERE id=$1", archived["id"])
            for enabled in (True, False):
                updated = await update_money_plan(
                    pool, user_id=user, plan_id=normal["id"], changes={"repeat_after_end": enabled},
                )
                assert updated["repeat_after_end"] is enabled

            await create_due_money_plans(pool, now=ends_at, user_id=user)
            assert len(await list_money_plans(pool, user_id=user, status=None)) == 2

            await update_money_plan(pool, user_id=user, plan_id=normal["id"], changes={"repeat_after_end": True})
            manual = await create_money_plan(
                pool, user_id=user, name="Already planned", period="custom",
                starts_at=ends_at, ends_at=midnight(date(2028, 3, 1)),
            )
            await create_due_money_plans(pool, now=ends_at, user_id=user)
            plans = await list_money_plans(pool, user_id=user, status=None)
            assert len(plans) == 3
            assert plans[0]["id"] == manual["id"]
            assert plans[0]["repeat_after_end"] is False
            assert (await get_money_plan(pool, user_id=user, plan_id=normal["id"]))["repeat_generated_at"] is not None
        finally:
            await pool.execute("DELETE FROM users WHERE id=$1", user)
