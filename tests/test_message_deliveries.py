import os
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import asyncpg
import pytest

from app.services import message_deliveries as deliveries


@pytest.mark.parametrize(("body", "segments"), [
    ("a" * 160, 1), ("a" * 161, 2), ("^" * 81, 2), ("^" * 153, 3),
    ("中" * 70, 1), ("中" * 71, 2), ("😀" * 36, 2), ("😀" * 67, 3),
])
def test_sms_segment_cost(body, segments):
    assert deliveries.sms_segments(body) == segments


async def test_alert_deliveries_use_assigned_allowances(monkeypatch):
    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated disposable database")
    conn = await asyncpg.connect(dsn)
    outer = conn.transaction()
    await outer.start()

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn

    pool = Pool()
    send_email, send_sms = Mock(), AsyncMock()
    monkeypatch.setattr(deliveries, "send_email", send_email)
    monkeypatch.setattr(deliveries, "send_sms", send_sms)
    try:
        plan = await conn.fetchval("""
            INSERT INTO plans (key,name,monthly_sms,monthly_email) VALUES ($1,'Alert plan',10,5) RETURNING id
        """, f"p_{uuid4().hex}")
        user = await conn.fetchval("""
            INSERT INTO users (email, first_name,last_name,password_hash,plan_id,email_verified_at,
                               phone_e164,phone_verified_at,sms_opt_in_at)
            VALUES ($1,'Test','User','unused',$2,now(),'+254712301980',now(),now()) RETURNING id
        """, f"{uuid4()}@example.com", plan)

        async def send(channel, body):
            nid = await conn.fetchval("""
                INSERT INTO notifications (user_id,type,title,body) VALUES ($1,'money_plan_alert','Fuel',$2) RETURNING id
            """, user, body)
            await conn.execute("""
                INSERT INTO message_deliveries (notification_id,user_id,channel,body) VALUES ($1,$2,$3,$4)
            """, nid, user, channel, body)
            assert await deliveries.dispatch_next(pool)
            return await conn.fetchval("SELECT status FROM message_deliveries WHERE notification_id=$1", nid)

        async def warnings():
            return await conn.fetch("""
                SELECT body FROM notifications WHERE user_id=$1 AND type='message_allowance' ORDER BY body
            """, user)

        for _ in range(3):
            assert await send("email", "Fuel") == "sent"
            assert await send("sms", "a" * 161) == "sent"
        assert await warnings() == []
        assert await send("email", "Fuel") == "sent"
        assert (await warnings())[0]["body"].startswith("You have 1 email message remaining")
        assert await send("sms", "a" * 161) == "sent"
        assert len(await warnings()) == 2
        assert any("2 SMS messages remaining" in row["body"] for row in await warnings())
        assert await send("email", "Fuel") == "sent"
        assert await send("email", "Fuel") == "over_quota"
        await conn.execute("UPDATE users SET sms_opt_in_at=NULL WHERE id=$1", user)
        assert await send("sms", "Fuel") == "suppressed"
        assert not await deliveries.dispatch_next(pool)
        assert len(await warnings()) == 2
        assert send_email.call_count == 5 and send_sms.await_count == 4
    finally:
        await outer.rollback()
        await conn.close()


async def test_parallel_workers_cannot_exceed_the_remaining_allowance(monkeypatch):
    import asyncio

    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated disposable database")
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3)
    user, plan = uuid4(), uuid4()
    sender = Mock()
    monkeypatch.setattr(deliveries, "send_email", sender)
    try:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("""
                INSERT INTO plans (id,key,name,monthly_email) VALUES ($1,$2,'One email',1)
            """, plan, f"p_{plan.hex}")
            await conn.execute("""
                INSERT INTO users (id,email,first_name,last_name,password_hash,plan_id,email_verified_at)
                VALUES ($1,$2,'Test','User','unused',$3,now())
            """, user, f"{user}@example.com", plan)
            await conn.execute("""
                WITH notices AS (
                    INSERT INTO notifications (user_id,type,title,body)
                    SELECT $1,'money_plan_alert','Food','Alert' FROM generate_series(1,2)
                    RETURNING id,user_id,body
                )
                INSERT INTO message_deliveries (notification_id,user_id,channel,body)
                SELECT id,user_id,'email',body FROM notices
            """, user)
        assert await asyncio.gather(deliveries.dispatch_next(pool), deliveries.dispatch_next(pool)) == [True, True]
        assert sender.call_count == 1
        statuses = await pool.fetch("SELECT status FROM message_deliveries WHERE user_id=$1 ORDER BY status", user)
        assert [r["status"] for r in statuses] == ["over_quota", "sent"]
        assert await pool.fetchval("SELECT count(*) FROM notifications WHERE type='message_allowance' AND user_id=$1", user) == 1
    finally:
        await pool.execute("DELETE FROM users WHERE id=$1", user)
        await pool.execute("DELETE FROM plans WHERE id=$1", plan)
        await pool.close()
