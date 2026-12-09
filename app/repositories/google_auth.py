import json
from uuid import UUID

import asyncpg

from app.services.google_oauth import GoogleProfile, OAuthFailure


async def find_linked_account(pool: asyncpg.Pool, subject: str) -> asyncpg.Record | None:
    return await pool.fetchrow(
        """
        SELECT u.id, u.role, u.session_version
        FROM user_identities ui JOIN users u ON u.id = ui.user_id
        WHERE ui.provider = 'google' AND ui.provider_subject = $1 AND ui.unlinked_at IS NULL
        """,
        subject,
    )


async def mark_linked_login(pool: asyncpg.Pool, subject: str, user_id: UUID, session_version: int, picture: str | None = None) -> bool:
    return await pool.fetchval(
        """
        UPDATE user_identities ui SET last_login_at = now(), picture_url = $4
        FROM users u
        WHERE u.id = ui.user_id AND u.id = $2 AND u.role = 'user' AND u.session_version = $3
          AND ui.provider = 'google' AND ui.provider_subject = $1 AND ui.unlinked_at IS NULL
        RETURNING true
        """,
        subject, user_id, session_version, picture,
    ) is True


async def match_account_email(pool: asyncpg.Pool, email: str) -> asyncpg.Record | None:
    return await pool.fetchrow("SELECT id, role FROM users WHERE lower(email) = lower($1)", email)


async def connect_identity(
    pool: asyncpg.Pool, user_id: UUID, version: int, profile: GoogleProfile, *, sign_in: bool = False,
) -> str | None:
    async with pool.acquire() as conn, conn.transaction():
        account = await conn.fetchrow(
            "SELECT email, email_verified_at, role, session_version FROM users WHERE id = $1 FOR UPDATE", user_id,
        )
        if account is None or account["role"] != "user" or account["session_version"] != version:
            raise OAuthFailure("link_session_changed")
        if sign_in and account["email"].lower() != profile.email.lower():
            raise OAuthFailure("link_session_changed")
        if account["email_verified_at"] is None:
            raise OAuthFailure("local_email_unverified")

        already_linked = await conn.fetchval(
            """
            SELECT provider_subject FROM user_identities
            WHERE user_id = $1 AND provider = 'google' AND unlinked_at IS NULL
            """,
            user_id,
        )
        if already_linked is not None:
            if already_linked != profile.sub:
                raise OAuthFailure("google_already_connected")
            return None

        claimed_by = await conn.fetchval("SELECT id FROM users WHERE lower(email) = lower($1)", profile.email)
        if claimed_by is not None and claimed_by != user_id:
            raise OAuthFailure("link_refused_existing_email")

        await insert_google_identity(conn, user_id, profile)
        return account["email"]


async def insert_google_identity(conn: asyncpg.Connection, user_id: UUID, profile: GoogleProfile) -> None:
    inserted = await conn.fetchval(
        """
        INSERT INTO user_identities (user_id, provider, provider_subject, email_at_link, email_verified_at_link, hd, picture_url)
        VALUES ($1, 'google', $2, $3, true, $4, $5)
        ON CONFLICT (provider, provider_subject) WHERE unlinked_at IS NULL DO NOTHING
        RETURNING id
        """,
        user_id, profile.sub, profile.email, profile.hd, profile.picture,
    )
    if inserted is None:
        raise OAuthFailure("google_already_connected")


async def google_connection(pool: asyncpg.Pool, user_id: UUID) -> dict | None:
    row = await pool.fetchrow(
        """
        SELECT email_at_link AS email, linked_at, last_login_at FROM user_identities
        WHERE user_id = $1 AND provider = 'google' AND unlinked_at IS NULL
        """,
        user_id,
    )
    return dict(row) if row else None


async def disconnect_identity(pool: asyncpg.Pool, user_id: UUID, version: int) -> int | None:
    async with pool.acquire() as conn, conn.transaction():
        account = await conn.fetchrow("SELECT role, session_version FROM users WHERE id = $1 FOR UPDATE", user_id)
        if account is None or account["role"] != "user" or account["session_version"] != version:
            raise OAuthFailure("link_session_changed")
        changed = await conn.fetchval(
            """
            UPDATE user_identities SET unlinked_at = now()
            WHERE user_id = $1 AND provider = 'google' AND unlinked_at IS NULL RETURNING id
            """,
            user_id,
        )
        if changed is None:
            return None
        return await conn.fetchval(
            "UPDATE users SET session_version = session_version + 1 WHERE id = $1 RETURNING session_version",
            user_id,
        )


async def audit_google_event(
    pool: asyncpg.Pool, event: str, *, user_id: UUID | None, ip: str | None, user_agent: str | None, reason: str | None,
) -> None:
    await pool.execute(
        """
        INSERT INTO auth_events (user_id, event, method, ip, user_agent, detail)
        VALUES ($1, $2, 'google', $3::inet, $4, $5::jsonb)
        """,
        user_id, event, ip, user_agent, json.dumps({"reason": reason} if reason else {}),
    )
