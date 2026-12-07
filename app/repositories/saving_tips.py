from datetime import date
from uuid import UUID

import asyncpg

_TIP_COLUMNS = "id, title, body, theme, contributor, source_type, source_url, reviewed_at"
_ADMIN_COLUMNS = f"{_TIP_COLUMNS}, is_active"


async def list_active_tips(pool: asyncpg.Pool) -> list[dict]:
    rows = await pool.fetch(f"""
        SELECT {_TIP_COLUMNS}
        FROM saving_tips
        WHERE is_active
        ORDER BY theme, title, id
    """)
    themes: dict[str, list[dict]] = {}
    for row in rows:
        tip = dict(row)
        theme = tip.pop("theme")
        themes.setdefault(theme, []).append(tip)
    return [{"theme": theme, "tips": tips} for theme, tips in themes.items()]


async def list_all_tips(pool: asyncpg.Pool) -> list[dict]:
    rows = await pool.fetch(f"SELECT {_ADMIN_COLUMNS} FROM saving_tips ORDER BY theme, title, id")
    return [dict(row) for row in rows]


async def create_tip(pool: asyncpg.Pool, *, title: str, body: str, theme: str, contributor: str, source_type: str,
                     source_url: str, reviewed_at: date) -> dict:
    row = await pool.fetchrow(f"""
        INSERT INTO saving_tips (title, body, theme, contributor, source_type, source_url, reviewed_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        RETURNING {_ADMIN_COLUMNS}
    """, title, body, theme, contributor, source_type, source_url, reviewed_at)
    return dict(row)


async def update_tip(pool: asyncpg.Pool, tip_id: UUID, changes: dict) -> dict | None:
    # Every editable column is non-null; omitted fields keep their current value.
    row = await pool.fetchrow(f"""
        UPDATE saving_tips SET
            title = COALESCE($2, title), body = COALESCE($3, body), theme = COALESCE($4, theme),
            contributor = COALESCE($5, contributor), source_type = COALESCE($6, source_type),
            source_url = COALESCE($7, source_url), reviewed_at = COALESCE($8, reviewed_at),
            is_active = COALESCE($9, is_active)
        WHERE id = $1
        RETURNING {_ADMIN_COLUMNS}
    """, tip_id, changes.get("title"), changes.get("body"), changes.get("theme"), changes.get("contributor"),
        changes.get("source_type"), changes.get("source_url"), changes.get("reviewed_at"), changes.get("is_active"))
    return dict(row) if row is not None else None
