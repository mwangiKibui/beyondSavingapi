from typing import Literal
from uuid import UUID

import asyncpg


class LegalDocumentsUnavailable(Exception):
    pass


class LegalDocumentsChanged(Exception):
    pass


class ConsentUserMissing(Exception):
    pass


async def current_documents(db: asyncpg.Pool | asyncpg.Connection) -> list[dict]:
    rows = await db.fetch(
        """
        SELECT id, kind, version, url
        FROM legal_documents WHERE is_current
        ORDER BY CASE kind WHEN 'terms' THEN 0 ELSE 1 END
        """
    )
    if len(rows) != 2 or {row["kind"] for row in rows} != {"terms", "privacy"}:
        raise LegalDocumentsUnavailable
    return [dict(row) for row in rows]


async def record_consent(
    conn: asyncpg.Connection,
    *,
    user_id: UUID,
    method: Literal["signup_email", "signup_google", "prompt"],
    document_ids: list[UUID] | None,
    ip: str | None,
    user_agent: str | None,
) -> None:
    # Hold the current document versions through commit. Locking the user row
    # serializes retries without altering the append-only consent history.
    await conn.execute("LOCK TABLE legal_documents IN SHARE MODE")
    current = [document["id"] for document in await current_documents(conn)]
    if document_ids is not None and (len(document_ids) != len(current) or set(document_ids) != set(current)):
        raise LegalDocumentsChanged

    if await conn.fetchval("SELECT id FROM users WHERE id = $1 FOR NO KEY UPDATE", user_id) is None:
        raise ConsentUserMissing

    await conn.execute(
        """
        INSERT INTO user_consents (user_id, document_id, method, ip, user_agent)
        SELECT $1, document.document_id, $3, $4::inet, $5
        FROM unnest($2::uuid[]) AS document(document_id)
        WHERE NOT EXISTS (
            SELECT 1 FROM user_consents existing
            WHERE existing.user_id = $1 AND existing.document_id = document.document_id
        )
        """,
        user_id, current, method, ip, user_agent,
    )
