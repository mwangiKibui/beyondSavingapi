"""Remember an explicit category or funds transfer as a private payee preference."""

from dataclasses import asdict, dataclass
from uuid import UUID

import asyncpg

from app.repositories.category_suggestions import get_rows_for_rule_update, set_preferred_rules
from app.services.category_suggestions import Directory, rule_key
from app.services.directory_cache import get_directory
from app.services.merchant_keys import extract_key


@dataclass(frozen=True)
class TransferPreference:
    transfer_reason_id: UUID
    source_account_id: UUID | None
    source_sub_ledger_id: UUID | None
    source_description: str | None


RuleChoice = UUID | TransferPreference


def plan_preferred(
    rows: list[dict], choice_by_transaction: dict[UUID, RuleChoice], *, secret: str, directory: Directory
) -> list[dict]:
    """One preference per (key, account, direction); a key chosen twice in
    one request keeps the last choice. Rows with no key are skipped."""
    plans: dict[tuple, dict] = {}
    for row in rows:
        choice = choice_by_transaction.get(row["id"])
        if choice is None:
            continue
        key = extract_key(provider=row["provider"], description=row["description"], direction=row["direction"],
                          secret=secret)
        rk = rule_key(key, directory)
        if rk is None:
            continue
        kind, value, provider = rk
        if isinstance(choice, TransferPreference):
            target = {"category_id": None, **asdict(choice)}
        else:
            target = {"category_id": choice}
        plans[(kind, value, provider, key.account_hash, row["direction"])] = {
            "key_kind": kind, "key_value": value, "provider": provider, "account_hash": key.account_hash,
            "direction": row["direction"], "amount": float(row["amount"]), **target,
        }
    return list(plans.values())


async def remember_preferred(
    pool: asyncpg.Pool, *, user_id: UUID, choice_by_transaction: dict[UUID, RuleChoice], secret: str
) -> int:
    """Returns how many payees' preferences were set."""
    if not choice_by_transaction:
        return 0
    rows = await get_rows_for_rule_update(pool, transaction_ids=list(choice_by_transaction), user_id=user_id)
    directory = await get_directory(pool)
    plans = plan_preferred(rows, choice_by_transaction, secret=secret, directory=directory)
    await set_preferred_rules(pool, user_id=user_id, preferences=plans)
    return len(plans)
