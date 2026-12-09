import hmac
import re
import secrets
from uuid import UUID, uuid4

from app.core.config import get_settings
from app.services.sms import send_sms


class PhoneError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class SMSConsentRequired(PhoneError):
    def __init__(self):
        super().__init__(422, "Verify your phone number and enable SMS alerts to use this channel.")


def normalise_phone(raw: str) -> str:
    phone = re.sub(r"[\s()-]", "", raw)
    match = re.fullmatch(r"(?:0|\+?254)([17][0-9]{8})", phone)
    if not match:
        raise PhoneError(422, "Enter a Kenyan mobile number, such as 0712 345 678.")
    return "+254" + match[1]


def _digest(challenge: UUID, code: str) -> bytes:
    return hmac.digest(get_settings().jwt_secret.encode(), f"phone:{challenge}:{code}".encode(), "sha256")


async def sms_recipient(conn, user_id: UUID) -> str | None:
    return await conn.fetchval(
        "SELECT phone_e164 FROM users WHERE id=$1 AND phone_verified_at IS NOT NULL AND sms_opt_in_at IS NOT NULL "
        "FOR SHARE", user_id,
    )


async def require_sms(conn, user_id: UUID) -> None:
    if not await sms_recipient(conn, user_id):
        raise SMSConsentRequired()


async def contact(conn, user_id: UUID, *, lock: bool = False) -> dict:
    row = await conn.fetchrow(
        "SELECT phone_e164 AS phone, phone_verified_at IS NOT NULL AS verified, sms_opt_in_at IS NOT NULL AS sms_opt_in "
        "FROM users WHERE id=$1" + (" FOR UPDATE" if lock else ""), user_id,
    )
    if not row:
        raise PhoneError(404, "Account not found.")
    return dict(row)


async def request_code(pool, user_id: UUID, raw: str) -> dict:
    phone = normalise_phone(raw)
    async with pool.acquire() as conn, conn.transaction():
        current = await contact(conn, user_id, lock=True)
        if current["verified"] and current["phone"] == phone:
            return current
        if await conn.fetchval("SELECT EXISTS(SELECT FROM users WHERE phone_e164=$1 AND phone_verified_at IS NOT NULL AND id<>$2)", phone, user_id):
            raise PhoneError(409, "That phone number is already verified on another account.")
        hourly, daily = await conn.fetchrow(
            "SELECT count(*) FILTER (WHERE created_at > now()-interval '1 hour'), count(*) FROM phone_verifications "
            "WHERE user_id=$1 AND created_at > now()-interval '1 day'", user_id,
        )
        if hourly >= 3 or daily >= 10:
            raise PhoneError(429, "Too many verification codes requested. Try again later.")
        challenge, code = uuid4(), f"{secrets.randbelow(1_000_000):06d}"
        await conn.execute("UPDATE phone_verifications SET consumed_at=now() WHERE user_id=$1 AND consumed_at IS NULL", user_id)
        await conn.execute(
            "INSERT INTO phone_verifications(id,user_id,phone_e164,code_hash,expires_at) VALUES($1,$2,$3,$4,now()+interval '10 minutes')",
            challenge, user_id, phone, _digest(challenge, code),
        )
        await conn.execute("UPDATE users SET phone_e164=$2, phone_verified_at=NULL, sms_opt_in_at=NULL WHERE id=$1", user_id, phone)
        await send_sms(get_settings(), phone, f"Your Centrail verification code is {code}. It expires in 10 minutes.")
        return await contact(conn, user_id)


async def verify_code(pool, user_id: UUID, code: str) -> dict:
    async with pool.acquire() as conn, conn.transaction():
        current = await contact(conn, user_id, lock=True)
        challenge = await conn.fetchrow(
            "SELECT id,code_hash FROM phone_verifications WHERE user_id=$1 AND phone_e164=$2 AND consumed_at IS NULL "
            "AND attempts<5 AND expires_at>clock_timestamp() ORDER BY created_at DESC LIMIT 1", user_id, current["phone"],
        )
        if challenge and hmac.compare_digest(challenge["code_hash"], _digest(challenge["id"], code)):
            await conn.execute("UPDATE phone_verifications SET consumed_at=now() WHERE id=$1", challenge["id"])
            await conn.execute("UPDATE users SET phone_verified_at=now() WHERE id=$1", user_id)
            return await contact(conn, user_id)
        if challenge:
            await conn.execute("UPDATE phone_verifications SET attempts=attempts+1 WHERE id=$1", challenge["id"])
    # Commit a failed attempt before reporting it to the client.
    raise PhoneError(422, "The verification code is invalid or expired.")


async def set_consent(pool, user_id: UUID, opt_in: bool) -> dict:
    async with pool.acquire() as conn, conn.transaction():
        current = await contact(conn, user_id, lock=True)
        if opt_in and not current["verified"]:
            raise SMSConsentRequired()
        await conn.execute(
            "UPDATE users SET sms_opt_in_at=CASE WHEN $2 THEN COALESCE(sms_opt_in_at,now()) END WHERE id=$1", user_id, opt_in,
        )
        return await contact(conn, user_id)


async def remove_phone(pool, user_id: UUID) -> dict:
    async with pool.acquire() as conn, conn.transaction():
        await contact(conn, user_id, lock=True)
        await conn.execute("UPDATE users SET phone_e164=NULL,phone_verified_at=NULL,sms_opt_in_at=NULL WHERE id=$1", user_id)
        await conn.execute("UPDATE phone_verifications SET consumed_at=now() WHERE user_id=$1 AND consumed_at IS NULL", user_id)
        return await contact(conn, user_id)
