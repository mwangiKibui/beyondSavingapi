"""Dispatch opted-in spending alerts and account for provider-accepted deliveries."""

import asyncio
import logging
import smtplib
from dataclasses import dataclass
from datetime import date
from uuid import UUID

import asyncpg

from app.core.config import get_settings
from app.services.email.sender import send_email
from app.services.phone_contacts import sms_recipient
from app.services.sms import SMSRejected, send_sms

logger = logging.getLogger(__name__)

# GSM 03.38 uses one septet for basic characters and two for extension characters.
_GSM_BASIC = set(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?¡"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM_EXTENDED = set("\f^{}\\[~]|€")


def sms_segments(body: str) -> int:
    if all(char in _GSM_BASIC or char in _GSM_EXTENDED for char in body):
        widths = [2 if char in _GSM_EXTENDED else 1 for char in body]
        single, multipart = 160, 153
    else:
        widths = [2 if ord(char) > 0xFFFF else 1 for char in body]
        single, multipart = 70, 67
    if sum(widths) <= single:
        return 1
    # Both extension escapes and UTF-16 surrogate pairs stay within one part.
    parts, occupied = 1, 0
    for width in widths:
        if occupied + width > multipart:
            parts += 1
            occupied = 0
        occupied += width
    return parts



@dataclass(frozen=True)
class Delivery:
    notification_id: UUID
    user_id: UUID
    channel: str
    title: str
    body: str
    month: date
    units: int


async def _claim(conn):
    row = await conn.fetchrow("""
        SELECT d.notification_id, d.user_id, d.channel, n.title, d.body,
               date_trunc('month', now() AT TIME ZONE 'Africa/Nairobi')::date AS month,
               CASE d.channel WHEN 'email' THEN p.monthly_email ELSE p.monthly_sms END AS allowance
        FROM message_deliveries d JOIN notifications n ON n.id=d.notification_id AND n.user_id=d.user_id
        JOIN users u ON u.id=d.user_id JOIN plans p ON p.id=u.plan_id
        WHERE d.status='queued' ORDER BY d.created_at, d.notification_id, d.channel
        LIMIT 1 FOR UPDATE OF d SKIP LOCKED
    """)
    if row is None:
        return None
    delivery = Delivery(
        row["notification_id"], row["user_id"], row["channel"], row["title"], row["body"],
        row["month"], sms_segments(row["body"]) if row["channel"] == "sms" else 1,
    )
    key = (delivery.user_id, delivery.channel, delivery.month)
    await conn.execute("""
        INSERT INTO monthly_message_usage (user_id, channel, allowance_month) VALUES ($1,$2,$3)
        ON CONFLICT DO NOTHING
    """, *key)
    reserved = await conn.fetchval("""
        UPDATE monthly_message_usage SET reserved=reserved+$4
        WHERE user_id=$1 AND channel=$2 AND allowance_month=$3
          AND ($5::bigint IS NULL OR used+reserved+$4 <= $5)
        RETURNING true
    """, *key, delivery.units, row["allowance"])
    await conn.execute("""
        UPDATE message_deliveries SET status=$3, allowance_month=$4, units=$5
        WHERE notification_id=$1 AND channel=$2
    """, delivery.notification_id, delivery.channel, "sending" if reserved else "over_quota",
        delivery.month, delivery.units)
    return delivery if reserved else False


async def _finish(conn, delivery, status):
    # Only the first completion for this delivery can move the usage counters.
    changed = await conn.fetchval("""
        UPDATE message_deliveries SET status=$3 WHERE notification_id=$1 AND channel=$2 AND status='sending'
        RETURNING true
    """, delivery.notification_id, delivery.channel, status)
    if not changed or status == "unconfirmed":
        return
    key = (delivery.user_id, delivery.channel, delivery.month)
    used = await conn.fetchval("""
        UPDATE monthly_message_usage SET reserved=reserved-$4, used=used+$5
        WHERE user_id=$1 AND channel=$2 AND allowance_month=$3 RETURNING used
    """, *key, delivery.units, delivery.units if status == "sent" else 0)
    if status != "sent":
        return
    allowance = await conn.fetchval("""
        SELECT CASE $2::text WHEN 'sms' THEN p.monthly_sms ELSE p.monthly_email END
        FROM users u JOIN plans p ON p.id=u.plan_id WHERE u.id=$1
    """, delivery.user_id, delivery.channel)
    if not allowance or used * 5 < allowance * 4:
        return
    first_warning = await conn.fetchval("""
        UPDATE monthly_message_usage SET warned=true
        WHERE user_id=$1 AND channel=$2 AND allowance_month=$3 AND NOT warned RETURNING true
    """, *key)
    if first_warning:
        label = "SMS" if delivery.channel == "sms" else "email"
        remaining = max(0, allowance - used)
        unit = "message" if remaining == 1 else "messages"
        await conn.execute("""
            INSERT INTO notifications (user_id, type, title, body) VALUES ($1,'message_allowance',$2,$3)
        """, delivery.user_id, f"Monthly {label} allowance",
            f"You have {remaining:,} {label} {unit} remaining this month out of {allowance:,}.")


async def dispatch_next(pool: asyncpg.Pool) -> bool:
    async with pool.acquire() as conn, conn.transaction():
        delivery = await _claim(conn)
    if delivery is None:
        return False
    if delivery is False:
        return True
    settings = get_settings()
    async with pool.acquire() as conn, conn.transaction():
        if delivery.channel == "sms":
            recipient = await sms_recipient(conn, delivery.user_id)
        else:
            recipient = await conn.fetchval("""
                SELECT email FROM users WHERE id=$1 AND email_verified_at IS NOT NULL
            """, delivery.user_id)
        status = "suppressed"
        if recipient:
            try:
                if delivery.channel == "sms":
                    await send_sms(settings, recipient, delivery.body)
                else:
                    await asyncio.to_thread(send_email, settings, recipient, delivery.title, delivery.body,
                                            sender=settings.email_from_alerts, stream=settings.email_alert_stream)
                status = "sent"
            except (SMSRejected, smtplib.SMTPRecipientsRefused, smtplib.SMTPResponseException, ConnectionRefusedError) as exc:
                logger.warning("%s submission rejected for %s (%s)", delivery.channel, delivery.notification_id, type(exc).__name__)
                status = "failed"
            except Exception as exc:
                # A dropped response may follow a successful submission. Never
                # automatically resubmit it or mark it as provider-accepted.
                logger.warning("Unconfirmed %s submission for %s (%s)",
                               delivery.channel, delivery.notification_id, type(exc).__name__)
                status = "unconfirmed"
        await _finish(conn, delivery, status)
    return True


async def watch_message_deliveries(pool: asyncpg.Pool) -> None:
    while True:
        try:
            if await dispatch_next(pool):
                continue
        except Exception:
            logger.exception("Could not process queued alert delivery")
        await asyncio.sleep(5)
