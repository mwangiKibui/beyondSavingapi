"""The closed-period guard (ab-169): every write that would change a
transaction or allocation dated in a closed period is refused with 409.

Callers go through this module (and it through the repository module, not
names imported from it) so tests can stand in for the lookups in one place.
"""

from datetime import date
from uuid import UUID

import asyncpg

from app.repositories import closed_periods as repo
from app.services.allocations import AllocationRejected

CLOSED_PERIOD = "Unlock this period before changing its transactions or allocations."


class PeriodClosed(AllocationRejected):
    def __init__(self):
        super().__init__(409, CLOSED_PERIOD)


async def closed_ids(conn: asyncpg.Pool | asyncpg.Connection, transaction_ids) -> set[UUID]:
    return await repo.closed_transaction_ids(conn, transaction_ids=list(transaction_ids))


async def assert_open(conn: asyncpg.Pool | asyncpg.Connection, transaction_ids) -> None:
    """Raises PeriodClosed when any of these transactions is dated in a
    closed period."""
    if await closed_ids(conn, transaction_ids):
        raise PeriodClosed()


async def assert_dates_open(conn: asyncpg.Pool | asyncpg.Connection, *, account_id: UUID, dates: list[date]) -> None:
    if await repo.closed_dates(conn, account_id=account_id, dates=list(dates)):
        raise PeriodClosed()


async def assert_import_open(conn: asyncpg.Pool | asyncpg.Connection, *, import_id: UUID) -> None:
    """Raises PeriodClosed when any row this upload added is dated in a
    closed period (its own or an overlapping statement's)."""
    if await repo.import_has_closed_rows(conn, import_id=import_id):
        raise PeriodClosed()
