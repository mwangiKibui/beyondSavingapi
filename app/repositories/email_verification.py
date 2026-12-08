import secrets
from hashlib import sha256
from uuid import UUID

import asyncpg


class VerificationRateLimited(Exception):
    pass


def _hash_token(token: str) -> str:
    return sha256(token.encode()).hexdigest()


async def issue_verification_token(pool: asyncpg.Pool, user_id: UUID) -> tuple[str, str] | None:
    token = secrets.token_urlsafe(32)
    async with pool.acquire() as conn, conn.transaction():
        user = await conn.fetchrow(
            "SELECT email, email_verified_at FROM users WHERE id = $1 FOR UPDATE", user_id,
        )
        if user is None or user["email_verified_at"] is not None:
            return None

        recent_count = await conn.fetchval(
            """
            SELECT count(*) FROM email_verification_tokens
            WHERE user_id = $1 AND created_at > now() - interval '1 hour'
            """,
            user_id,
        )
        if recent_count >= 3:
            raise VerificationRateLimited

        await conn.execute(
            "INSERT INTO email_verification_tokens (user_id, email, token_hash) VALUES ($1, $2, $3)",
            user_id, user["email"], _hash_token(token),
        )
    return user["email"], token


async def consume_verification_token(pool: asyncpg.Pool, token: str) -> bool:
    token_hash = _hash_token(token)
    async with pool.acquire() as conn, conn.transaction():
        user = await conn.fetchrow(
            """
            SELECT users.id, users.email, users.email_verified_at
            FROM users JOIN email_verification_tokens tokens ON tokens.user_id = users.id
            WHERE tokens.token_hash = $1 AND tokens.consumed_at IS NULL AND tokens.expires_at > now()
            FOR UPDATE OF users
            """,
            token_hash,
        )
        if user is None or user["email_verified_at"] is not None:
            return False

        consumed = await conn.fetchval(
            """
            UPDATE email_verification_tokens SET consumed_at = now()
            WHERE token_hash = $1 AND consumed_at IS NULL AND expires_at > now()
              AND lower(email) = lower($2)
            RETURNING id
            """,
            token_hash, user["email"],
        )
        if consumed is None:
            return False

        await conn.execute("UPDATE users SET email_verified_at = now() WHERE id = $1", user["id"])
        await conn.execute(
            "UPDATE email_verification_tokens SET consumed_at = now() WHERE user_id = $1 AND consumed_at IS NULL",
            user["id"],
        )
    return True
