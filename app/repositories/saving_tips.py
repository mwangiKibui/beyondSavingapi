import asyncpg


async def list_active_tips(pool: asyncpg.Pool) -> list[dict]:
    rows = await pool.fetch("""
        SELECT theme, id, title, body, contributor, source_type, source_url, reviewed_at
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
