import os
import re
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.db import get_pool
from app.core.security import get_current_user_id
from app.main import app
from app.services import phone_contacts
from app.services.sms import SMSUnavailable


@pytest.fixture
async def setup_phone(monkeypatch):
    dsn = os.getenv("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated test database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2) as pool:
        user = uuid4()
        mobile = f"+2547{user.int % 100_000_000:08d}"
        sender = AsyncMock()
        await pool.execute("INSERT INTO users(id,email,first_name,last_name,password_hash) VALUES($1,$2,'P','V','unused')", user, f"{user}@example.com")
        try:
            monkeypatch.setattr(phone_contacts, "send_sms", sender)
            monkeypatch.setitem(app.dependency_overrides, get_pool, lambda: pool)
            monkeypatch.setitem(app.dependency_overrides, get_current_user_id, lambda: user)
            async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
                yield client, pool, user, mobile, sender
        finally:
            await pool.execute("DELETE FROM users WHERE id=$1", user)


async def test_sms_eligibility_across_profile_plan_and_copy(setup_phone):
    client, pool, user, mobile, sender = setup_phone
    plan = await pool.fetchval("""
        INSERT INTO money_plans(user_id,period,starts_at,ends_at)
        VALUES($1,'custom',now(),now()+interval '2 days') RETURNING id""", user)
    category = await pool.fetchval("INSERT INTO categories(user_id,type,name) VALUES($1,'expense','Fuel') RETURNING id", user)
    await pool.execute("INSERT INTO money_plan_entries(plan_id,kind,label,amount,category_id) VALUES($1,'expense','Fuel',20,$2)", plan, category)
    path = f"/money-plans/{plan}"
    templates = {"alert_category_ids": [str(category)], "alert_level_templates": {"sms": {"80": "Fuel warning"}}}
    async def set_consent():
        return await client.put("/me/sms-consent", json={"opt_in": True})

    assert (await client.get("/me/phone")).json() == {"phone": None, "verified": False, "sms_opt_in": False}
    assert (await client.patch(path, json=templates)).status_code == 422
    assert (await set_consent()).status_code == 422
    assert (await client.put("/me/phone", json={"phone": "0" + mobile[4:]})).json()["phone"] == mobile
    code = re.search(r"\b\d{6}\b", sender.await_args.args[-1])[0]
    assert (await client.post("/me/phone/verify", json={"code": code})).json()["verified"]
    assert (await client.post("/me/phone/verify", json={"code": code})).status_code == 422
    assert (await client.patch(path, json=templates)).status_code == 422
    assert (await set_consent()).json()["sms_opt_in"]
    assert (await client.patch(path, json=templates)).status_code == 200
    assert await phone_contacts.sms_recipient(pool, user) == mobile
    second_phone = mobile.replace("+2547", "+2541")
    assert (await client.put("/me/phone", json={"phone": second_phone})).json() == {
        "phone": second_phone, "verified": False, "sms_opt_in": False}
    assert await phone_contacts.sms_recipient(pool, user) is None
    copy = {"name": "Copy", "period": "custom", "starts_at": "2030-01-01T00:00:00Z", "ends_at": "2030-02-01T00:00:00Z",
            "alerts": {"category_ids": [str(category)], "levels": {"sms": ["80"]}}}
    assert (await client.post(path + "/duplicate", json=copy)).status_code == 422
    assert await pool.fetchval("SELECT count(*) FROM money_plans WHERE user_id=$1", user) == 1
    assert (await client.delete("/me/phone")).json()["phone"] is None


async def test_verification_limits_and_expiry(setup_phone):
    client, pool, user, mobile, sender = setup_phone
    async def request():
        return await client.put("/me/phone", json={"phone": mobile})
    assert (await request()).status_code == 200
    code = re.search(r"\b\d{6}\b", sender.await_args.args[-1])[0]
    wrong = f"{(int(code)+1)%1000000:06}"
    for _ in range(5):
        assert (await client.post("/me/phone/verify", json={"code": wrong})).status_code == 422
    assert (await client.post("/me/phone/verify", json={"code": code})).status_code == 422
    assert (await request()).status_code == 200
    code = re.search(r"\b\d{6}\b", sender.await_args.args[-1])[0]
    await pool.execute("UPDATE phone_verifications SET expires_at=now() WHERE user_id=$1", user)
    assert (await client.post("/me/phone/verify", json={"code": code})).status_code == 422
    assert (await request()).status_code == 200
    assert (await request()).status_code == 429
    assert sender.await_count == 3


async def test_duplicate_phone_and_sender_failure_preserve_existing_contact(setup_phone):
    client, pool, user, mobile, sender = setup_phone
    other_user = uuid4()
    await pool.execute(
        "INSERT INTO users(id,email,first_name,last_name,password_hash,phone_e164,phone_verified_at)"
        " VALUES($1,$2,'V','P','unused',$3,now())", other_user, f"{other_user}@example.com", mobile,
    )
    try:
        assert (await client.put("/me/phone", json={"phone": mobile})).status_code == 409
        sender.assert_not_awaited()
        unused = mobile.replace("+2547", "+2541")
        sender.side_effect = SMSUnavailable()
        assert (await client.put("/me/phone", json={"phone": unused})).status_code == 503
        assert not (await client.get("/me/phone")).json()["phone"]
        assert not await pool.fetchval("SELECT count(*) FROM phone_verifications WHERE user_id=$1", user)
    finally:
        await pool.execute("DELETE FROM users WHERE id=$1", other_user)
