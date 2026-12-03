from uuid import UUID

import asyncpg


class DuplicateCategory(Exception):
    pass


# Whitelisted, not user-supplied directly - Pydantic's Literal already
# constrains sort_by before this is reached, but keeping the SQL fragment
# itself off free-form input is worth the belt-and-braces (matches
# accounts.py's _SORT_COLUMNS).
_SORT_COLUMNS = {
    "name": "name",
}

# Seeded for every new user on signup (ab-33) - a minimal MVP1 starting
# point for Kenyan household/personal finances; users add their own from
# here via the Add-category form (ab-29).
DEFAULT_CATEGORIES: list[tuple[str, str]] = [
    ("Rent", "expense"),
    ("Groceries", "expense"),
    ("Transport", "expense"),
    ("Airtime", "expense"),
    ("Utilities", "expense"),
    ("Dining Out", "expense"),
    ("Loan Repayment", "expense"),
    ("Family Support", "expense"),
    ("School Fees", "expense"),
    ("Medical", "expense"),
    ("Entertainment", "expense"),
    ("Subscriptions", "expense"),
    ("Clothing", "expense"),
    ("Household", "expense"),
    ("Salary", "income"),
    ("Gig Income", "income"),
    ("Business Income", "income"),
    ("Freelance", "income"),
    ("Rental Income", "income"),
    ("Gifts Received", "income"),
    # ab-258: common Kenyan payments none of the above fit, found while
    # building the starter merchant list (ab-257). Existing users get
    # these via beyondSavingdb migration 000017.
    ("Bank & mobile charges", "expense"),
    ("Taxes & government fees", "expense"),
    ("Statutory contributions", "expense"),
    ("Insurance", "expense"),
    ("Books & stationery", "expense"),
    ("Winnings", "income"),
    # ab-259: saving (SACCO deposits/shares, money-market funds) is neither
    # income nor spending; dividends and interest on deposits are income.
    # Existing users get these via beyondSavingdb migration 000026.
    ("SACCO savings", "expense"),
    ("Investments & money market", "expense"),
    ("SACCO dividends & interest", "income"),
    # ab-288: when nothing else fits; the row's note says what it was.
    # Existing users get these via beyondSavingdb migration 000031.
    ("Other", "expense"),
    ("Other", "income"),
    ("Overdraft charges", "expense"),
]

# Defaults that refine "expense" (categories.entry_type, ab-259); every
# other default is "general".
DEFAULT_ENTRY_TYPES: dict[str, str] = {
    "Loan Repayment": "loan_repayment",
    "SACCO savings": "saving",
    "Investments & money market": "saving",
}
SAVINGS_CATEGORY = "SACCO savings"
DIVIDENDS_CATEGORY = "SACCO dividends & interest"


async def get_categories_by_ids(pool: asyncpg.Pool, *, category_ids: list[UUID], user_id: UUID) -> list[dict]:
    """Looks up categories by id, scoped to the owning user - used by
    Create-allocations (ab-57) to confirm every category_id referenced by
    a split both exists and belongs to this user, and to check its type
    against the transaction's direction (ab-60). A missing id (wrong user,
    or doesn't exist) is simply absent from the result - caller compares
    the count/ids back against what was requested.
    """
    if not category_ids:
        return []
    rows = await pool.fetch(
        "SELECT id, name, type, entry_type, is_default FROM categories WHERE id = ANY($1::uuid[]) AND user_id = $2",
        category_ids,
        user_id,
    )
    return [dict(row) for row in rows]


async def seed_default_categories(conn: asyncpg.Connection, *, user_id: UUID) -> None:
    await conn.executemany(
        "INSERT INTO categories (user_id, name, type, is_default, entry_type) VALUES ($1, $2, $3, TRUE, $4)",
        [
            (user_id, name, category_type, DEFAULT_ENTRY_TYPES.get(name, "general"))
            for name, category_type in DEFAULT_CATEGORIES
        ],
    )


async def create_category(
    pool: asyncpg.Pool,
    *,
    user_id: UUID,
    name: str,
    category_type: str,
    entry_type: str = "general",
) -> dict:
    try:
        row = await pool.fetchrow(
            """
            INSERT INTO categories (user_id, name, type, entry_type)
            VALUES ($1, $2, $3, $4)
            RETURNING id, name, type, entry_type, is_default, created_at
            """,
            user_id,
            name,
            category_type,
            entry_type,
        )
    except asyncpg.UniqueViolationError as exc:
        raise DuplicateCategory() from exc
    return dict(row)


async def update_category(
    pool: asyncpg.Pool,
    *,
    category_id: UUID,
    user_id: UUID,
    name: str,
    entry_type: str | None = None,
) -> dict | None:
    """entry_type None keeps it; income categories stay "general" (the
    DB's categories_income_is_general check)."""
    try:
        row = await pool.fetchrow(
            """
            UPDATE categories
            SET name = $1,
                entry_type = CASE WHEN type = 'expense' THEN COALESCE($4, entry_type) ELSE entry_type END
            WHERE id = $2 AND user_id = $3
            RETURNING id, name, type, entry_type, is_default, created_at
            """,
            name,
            category_id,
            user_id,
            entry_type,
        )
    except asyncpg.UniqueViolationError as exc:
        raise DuplicateCategory() from exc
    return dict(row) if row else None


async def list_categories(
    pool: asyncpg.Pool,
    *,
    user_id: UUID,
    category_type: str,
    page: int,
    page_size: int,
    search: str | None,
    sort_by: str,
    sort_dir: str,
) -> tuple[list[dict], int]:
    base_query = """
        SELECT id, name, type, entry_type, is_default
        FROM categories
        WHERE user_id = $1
          AND type = $2
          AND ($3::text IS NULL OR name ILIKE '%' || $3 || '%')
    """
    params = [user_id, category_type, search]

    count_row = await pool.fetchrow(
        f"SELECT COUNT(*) AS total FROM ({base_query}) counted", *params
    )
    total = count_row["total"]

    sort_column = _SORT_COLUMNS[sort_by]
    order_direction = "ASC" if sort_dir == "asc" else "DESC"
    paged_query = f"""
        {base_query}
        ORDER BY {sort_column} {order_direction}
        LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}
    """
    rows = await pool.fetch(paged_query, *params, page_size, (page - 1) * page_size)

    return [dict(row) for row in rows], total
