import asyncio
import os
from uuid import uuid4

import asyncpg
import pytest

from app.repositories.money_plans import get_money_plan, update_money_plan
from app.services.money_plan_alerts import evaluate_plan_alerts


@pytest.mark.asyncio
async def test_plan_threshold_alerts_group_crossings_and_survive_worker_retry():
    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated PostgreSQL database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2) as pool:
        user = await pool.fetchval("""
            INSERT INTO users (email, first_name, last_name, password_hash, phone_e164, phone_verified_at, sms_opt_in_at)
            VALUES ($1, 'Alert', 'Test', 'unusable', $2, now(), now()) RETURNING id
        """, f"alerts-{uuid4()}@example.com", f"+2547{uuid4().int % 100000000:08d}")
        try:
            plan = await pool.fetchval("""
                INSERT INTO money_plans(user_id,name,period,starts_at,ends_at)
                VALUES($1, 'Test plan', 'custom', now() - interval '1 day', now() + interval '1 day') RETURNING id
            """, user)
            category = await pool.fetchval("""
                INSERT INTO categories (user_id,type,name) VALUES ($1,'expense','Groceries') RETURNING id
            """, user)
            unselected = await pool.fetchval("""
                INSERT INTO categories (user_id,type,name) VALUES ($1,'expense','Transport') RETURNING id
            """, user)
            account = await pool.fetchval("""
                INSERT INTO accounts (user_id,account_type,nickname,account_number)
                VALUES ($1,'bank','Test',$2) RETURNING id
            """, user, str(uuid4()))
            await pool.execute("""
                INSERT INTO money_plan_entries(plan_id,kind,label,amount,category_id)
                VALUES ($1,'expense','Groceries',1000,$2), ($1,'expense','Transport',1000,$3)
            """, plan, category, unselected)

            async def spend(amount, category_id=category, *, direction="out", import_id=None):
                await pool.execute("""
                    WITH tx AS (
                        INSERT INTO transactions(account_id,amount,direction,currency,txn_date,import_id)
                        VALUES ($1,$3,$4,'KES',(now() AT TIME ZONE 'Africa/Nairobi')::date,$5) RETURNING id
                    )
                    INSERT INTO allocations(transaction_id,category_id,amount,currency,original_amount,original_currency)
                    SELECT id,$2,$3,'KES',$3,'KES' FROM tx
                """, account, category_id, amount, direction, import_id)

            async def notifications():
                return await pool.fetch(
                    "SELECT state, body FROM notifications WHERE user_id=$1 AND money_plan_id=$2 AND title LIKE 'Spending update for %' ORDER BY created_at",
                    user, plan,
                )

            async def deliveries():
                return await pool.fetch("""
                    SELECT d.channel, d.body FROM message_deliveries d
                    JOIN notifications n ON n.id = d.notification_id
                    WHERE n.money_plan_id = $1 ORDER BY n.created_at, d.channel
                """, plan)

            await spend(700)
            await evaluate_plan_alerts(pool)
            assert not await notifications()
            await update_money_plan(pool, user_id=user, plan_id=plan, changes={
                "alert_category_ids": [category, uuid4()], "alert_threshold": 75,
                "alert_templates": {"app": "{plan} — {expenses}", "sms": "{expenses}", "email": "{plan}"},

            })
            await evaluate_plan_alerts(pool)
            assert not await notifications()
            await spend(1200, unselected)
            await spend(50)
            await evaluate_plan_alerts(pool)
            await evaluate_plan_alerts(pool)
            alerts = await notifications()
            assert len(alerts) == 1 and alerts[0]["state"] == "near"
            assert "Groceries: KES 750.00 of 1000.00" in alerts[0]["body"]
            assert alerts[0]["body"] == "Test plan — Groceries: KES 750.00 of 1000.00"
            assert [tuple(row) for row in await deliveries()] == [
                ("email", "Test plan"),
                ("sms", "Groceries: KES 750.00 of 1000.00"),
            ]
            assert await pool.fetchval("SELECT alert_category_ids FROM money_plans WHERE id=$1", plan) == [category]
            assert await pool.fetchval("SELECT alert_templates ->> 'email' FROM money_plans WHERE id=$1", plan) == "{plan}"
            legacy_detail = await get_money_plan(pool, user_id=user, plan_id=plan)
            assert legacy_detail["alert_level_templates"]["email"] == dict.fromkeys(("75", "100", "101"), "{plan}")
            await update_money_plan(pool, user_id=user, plan_id=plan, changes={
                "alert_level_templates": {"app": {
                    "75": "Spent {spent} on {category} of {cap}",
                    "100": "Reached {category}: {spent} of {cap}",
                    "101": "Over {category}: {spent} of {cap}",
                }},
            })
            detail = await get_money_plan(pool, user_id=user, plan_id=plan)
            assert detail["alert_category_ids"] == [category]
            assert set(detail["alert_level_templates"]) == {"app"}
            assert detail["alert_level_templates"]["app"]["100"] == "Reached {category}: {spent} of {cap}"
            wider = await pool.fetchval("""
                INSERT INTO money_plans(user_id,name,period,starts_at,ends_at,alert_category_ids,alert_level_templates)
                VALUES($1, 'Wider plan', 'custom', now() - interval '8 days', now() + interval '8 days',
                       ARRAY[$2::uuid], '{"app":{"80":"Monthly cap is {cap}"}}') RETURNING id
            """, user, category)
            await pool.execute("""
                INSERT INTO money_plan_entries(plan_id,kind,label,amount,category_id)
                VALUES ($1,'expense','Groceries',1250,$2)
            """, wider, category)
            await spend(250)
            await evaluate_plan_alerts(pool)
            alerts = await notifications()
            assert [alert["state"] for alert in alerts] == ["near", "at"]
            assert alerts[-1]["body"] == "Reached Groceries: KES 1,000.00 of KES 1,000.00"
            wider_alert = await pool.fetchrow(
                "SELECT state, body FROM notifications WHERE money_plan_id=$1", wider,
            )
            assert wider_alert["state"] == "near"
            assert wider_alert["body"] == "Monthly cap is KES 1,250.00"
            await spend(25)
            await evaluate_plan_alerts(pool)
            await evaluate_plan_alerts(pool)
            alerts = await notifications()
            assert len(alerts) == 3
            assert alerts[-1]["body"] == "Over Groceries: KES 1,025.00 of KES 1,000.00"
            await spend(50, direction="in")
            await evaluate_plan_alerts(pool)
            await evaluate_plan_alerts(pool)
            alerts = await notifications()
            assert len(alerts) == 4
            assert alerts[-1]["state"] is None
            assert "back within plan" in alerts[-1]["body"]

            import_id = await pool.fetchval("""
                INSERT INTO statement_imports(account_id,file_name,storage_key,status)
                VALUES($1,'Test alert upload','test-alert-upload','parsed') RETURNING id
            """, account)
            upload_plan = await pool.fetchval("""
                INSERT INTO money_plans(user_id,name,period,starts_at,ends_at,alert_category_ids,alert_level_templates)
                VALUES($1, 'Upload budget', 'custom', now() - interval '15 days', now() + interval '15 days',
                       ARRAY[$2::uuid,$3::uuid], '{"app":{"80":"{category} is at {spent} of {cap}"}}') RETURNING id
            """, user, category, unselected)
            await pool.execute("""
                INSERT INTO money_plan_entries(plan_id,kind,label,amount,category_id)
                VALUES ($1,'expense','Groceries',1500,$2), ($1,'expense','Transport',2000,$3)
            """, upload_plan, category, unselected)
            await spend(500, import_id=import_id)
            await spend(500, unselected, import_id=import_id)
            await evaluate_plan_alerts(pool)
            assert len(await notifications()) == 4
            assert await pool.fetchval(
                "SELECT over_cap FROM money_plan_alert_levels WHERE plan_id=$1 AND scope_key=$2",
                plan, str(category),
            ) is False
            await pool.execute("UPDATE statement_imports SET reviewed_at=now() WHERE id=$1", import_id)
            await evaluate_plan_alerts(pool)
            upload_alert, = await pool.fetch(
                "SELECT body FROM notifications WHERE money_plan_id=$1 AND title LIKE 'Spending update for %'", upload_plan,
            )
            assert "Groceries is at KES 1,475.00 of KES 1,500.00" in upload_alert["body"]
            assert "Transport is at KES 1,700.00 of KES 2,000.00" in upload_alert["body"]
            assert len(await notifications()) == 4
            assert await pool.fetchval(
                "SELECT over_cap FROM money_plan_alert_levels WHERE plan_id=$1 AND scope_key=$2",
                plan, str(category),
            ) is True
            await update_money_plan(pool, user_id=user, plan_id=plan, changes={
                "alert_templates": {"sms": "{expenses}", "email": "{plan}"},
            })
            await spend(100)
            await evaluate_plan_alerts(pool)
            await evaluate_plan_alerts(pool)
            assert len(await notifications()) == 5
            assert len(await deliveries()) == 4
        finally:
            await pool.execute("""
                DELETE FROM allocations WHERE transaction_id IN (
                    SELECT t.id FROM transactions t JOIN accounts a ON a.id = t.account_id WHERE a.user_id=$1
                )
            """, user)
            await pool.execute("DELETE FROM users WHERE id=$1", user)


@pytest.mark.asyncio
async def test_spending_pace_warns_once_before_thresholds_and_only_for_active_windows():
    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated PostgreSQL database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2) as pool:
        user = await pool.fetchval("""
            INSERT INTO users(email,first_name,last_name,password_hash)
            VALUES($1,'Pace','Test','unusable') RETURNING id
        """, f"pace-{uuid4()}@example.com")
        try:
            category = await pool.fetchval("""
                INSERT INTO categories(user_id,type,name) VALUES($1,'expense','Fuel') RETURNING id
            """, user)
            account = await pool.fetchval("""
                INSERT INTO accounts(user_id,account_type,nickname,account_number)
                VALUES($1,'bank','Test',$2) RETURNING id
            """, user, str(uuid4()))
            plans = {}
            for name, first_offset, last_offset, cap in [
                ("Month", -4, 25, 1000), ("Week", -2, 4, 500),
                ("On pace", -2, 3, 2000), ("Old", -5, -1, 1000), ("Threshold", -3, 25, 350),
            ]:
                plan = await pool.fetchval("""
                    INSERT INTO money_plans(user_id,name,period,starts_at,ends_at,alert_category_ids,alert_level_templates)
                    VALUES (
                        $1, $2, 'custom',
                        (((now() AT TIME ZONE 'Africa/Nairobi')::date + $3::integer)::timestamp AT TIME ZONE 'Africa/Nairobi'),
                        (((now() AT TIME ZONE 'Africa/Nairobi')::date + $4::integer + 1)::timestamp AT TIME ZONE 'Africa/Nairobi'),
                        ARRAY[$5::uuid], '{"app":{"80":"Fuel crossed 80%"}}'
                    ) RETURNING id
                """, user, name, first_offset, last_offset, category)
                plans[name] = plan
                await pool.execute("""
                    INSERT INTO money_plan_entries(plan_id,kind,label,amount,category_id)
                    VALUES($1,'expense','Fuel',$2,$3)
                """, plan, cap, category)

            async def spend(amount):
                await pool.execute("""
                    WITH tx AS (
                        INSERT INTO transactions(account_id,amount,direction,currency,txn_date)
                        VALUES($1,$3,'out','KES',(now() AT TIME ZONE 'Africa/Nairobi')::date)
                        RETURNING id
                    )
                    INSERT INTO allocations(transaction_id,category_id,amount,currency,original_amount,original_currency)
                    SELECT id,$2,$3,'KES',$3,'KES' FROM tx
                """, account, category, amount)

            await spend(300)
            await asyncio.gather(
                evaluate_plan_alerts(pool, user_id=user), evaluate_plan_alerts(pool, user_id=user),
            )
            notices = await pool.fetch("SELECT money_plan_id,title,body,state FROM notifications WHERE user_id=$1", user)
            assert {row["title"] for row in notices} == {
                "Spending pace for Week", "Spending pace for Month", "Spending update for Threshold",
            }
            assert len(notices) == 3
            week = next(row for row in notices if row["money_plan_id"] == plans["Week"])
            projected_date = await pool.fetchval(
                "SELECT to_char((now() AT TIME ZONE 'Africa/Nairobi')::date + 2, 'FMDD Mon YYYY')"
            )
            assert week["state"] is None
            assert f"by {projected_date}" in week["body"]

            await spend(125)
            await evaluate_plan_alerts(pool, user_id=user)
            notices = await pool.fetch("SELECT title FROM notifications WHERE user_id=$1", user)
            assert sum(row["title"] == "Spending pace for Week" for row in notices) == 1
            assert sum(row["title"] == "Spending update for Week" for row in notices) == 1
        finally:
            await pool.execute("""
                DELETE FROM allocations WHERE transaction_id IN (SELECT id FROM transactions WHERE account_id=$1)
            """, account)
            await pool.execute("DELETE FROM users WHERE id=$1", user)
