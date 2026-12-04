"""ab-312: the profile repository validates before it writes. SQL itself
is checked in the live run."""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.parsers.profiles.schema import InvalidStatementProfile
from app.repositories.statement_profiles import create_profile, list_active_profiles

VALID = {
    "date_format": "%d/%m/%Y",
    "table": {
        "columns": [
            {"role": "date", "header": "Date"},
            {"role": "description", "header": "Details"},
            {"role": "signed_amount", "header": "Amount"},
            {"role": "balance", "header": "Balance"},
        ],
        "column_bounds": "header_gaps",
    },
}


class Pool:
    def __init__(self, row=None, rows=()):
        self.fetchrow = AsyncMock(return_value=row)
        self.fetch = AsyncMock(return_value=list(rows))


async def test_an_invalid_profile_never_reaches_the_database():
    pool = Pool()
    with pytest.raises(InvalidStatementProfile):
        await create_profile(
            pool, institution_id=uuid4(), fingerprint="{}", profile={**VALID, "holder": "x"}, source="user"
        )
    pool.fetchrow.assert_not_called()


async def test_a_valid_profile_is_stored_normalised_with_defaults_filled():
    stored = {"id": uuid4(), "profile": "{}"}
    pool = Pool(row=stored)
    await create_profile(pool, institution_id=uuid4(), fingerprint="{}", profile=VALID, source="admin")
    args = pool.fetchrow.call_args.args
    saved = json.loads(args[3])
    assert saved["table"]["header_lines"] == 1 and saved["schema_version"] == 1
    assert args[4:] == ("admin", "draft", None)


async def test_active_profiles_come_back_with_their_json_decoded():
    pool = Pool(rows=[{"id": uuid4(), "profile": json.dumps(VALID)}])
    rows = await list_active_profiles(pool)
    assert rows[0]["profile"]["date_format"] == "%d/%m/%Y"


async def test_concurrent_restamps_preserve_layout_history_and_skip_stale_writers():
    import asyncio
    import os
    import asyncpg
    from app.repositories.statement_profiles import restamp_profile

    dsn = os.environ.get("LOANS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set LOANS_TEST_DATABASE_URL to a migrated test database")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2) as pool:
        institution = await pool.fetchval(
            "INSERT INTO institutions(name, type) VALUES ($1, 'bank') RETURNING id", f"Test bank {uuid4()}"
        )

        async def create(fingerprint, status="active"):
            return (await create_profile(pool, institution_id=institution, fingerprint=fingerprint,
                                         profile=VALID, source="admin", status=status))["id"]

        async def restamp(profile_id, old, new):
            await restamp_profile(pool, profile_id=profile_id, previous_fingerprint=old, fingerprint=new)

        try:
            retired = await create("current", "retired")
            first = await create("old-one")
            second = await create("old-two")
            await pool.execute("UPDATE statement_profiles SET usage_count=5 WHERE id=$1", second)
            own = [r["id"] for r in await list_active_profiles(pool) if r["institution_id"] == institution]
            assert own == [second, first]
            await asyncio.gather(restamp(first, "old-one", "current"), restamp(second, "old-two", "current"))
            await restamp(retired, "current", "unexpected")
            current = await pool.fetch(
                """SELECT id, version FROM statement_profiles
                   WHERE institution_id=$1 AND fingerprint='current' ORDER BY version""", institution
            )
            assert [r["version"] for r in current] == [1, 2]
            assert current[0]["id"] == retired
            winner = current[1]["id"]
            assert winner in (first, second)
            await restamp(winner, "old-one" if winner == first else "old-two", "stale")
            assert await pool.fetchval("SELECT fingerprint FROM statement_profiles WHERE id=$1", winner) == "current"
        finally:
            await pool.execute("DELETE FROM statement_profiles WHERE institution_id=$1", institution)
            await pool.execute("DELETE FROM institutions WHERE id=$1", institution)
