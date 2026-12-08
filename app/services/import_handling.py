"""Handles the rows of an import that need no decision (ab-281).

Runs on ONE connection the caller has opened a transaction on. Each
import is handled once (statement_imports.handled_at): by the worker
right after parsing, or - for imports parsed before ab-281 - the first
time their review opens. Rows the user already categorised, rows they
un-handled before (handling_dismissed) and paired transfers are left as
they are. Nothing here learns rules or votes, so nothing about a row -
a person's in particular - is shared.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID, uuid4

import asyncpg

from app.repositories.category_suggestions import create_categories, get_import_rows, set_preferred_rules
from app.repositories.row_handling import (
    delete_allocations,
    dismiss_handling,
    get_category,
    get_handled_transaction,
    get_import_to_handle,
    get_or_create_transfer_reason,
    get_owned_providers,
    get_rehandle_rows,
    get_hand_filed_legs,
    get_hand_pair_candidates,
    get_hand_paired,
    get_pair_candidates,
    get_waiting_transfer_legs,
    link_hand_pair,
    insert_handled_allocations,
    link_transfer_pair,
    lock_import,
    mark_import_handled,
    set_handled,
    set_transfer_group,
    unlink_transfer,
)
from app.services.allocations import CATEGORY_TYPE_FOR_DIRECTION, AllocationRejected
from app.services.loan_allocations import LoanRole, owned_loans, validate_category, validate_link
from app.services.closed_periods import assert_open, closed_ids
from app.services.category_suggestions import rule_key
from app.services.directory_cache import get_directory
from app.services.plan_entry_links import split_link_kind, validate_plan_entry_link
from app.services.merchant_keys import extract_key
from app.services.row_handling import (
    BETWEEN_MY_ACCOUNTS,
    PAIR_WINDOW_DAYS,
    Handling,
    classify_row,
    plan_hand_pairs,
    plan_pairs,
    plan_saving_pairs,
)


class HandlingRejected(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass
class HandleResult:
    counts: Counter = field(default_factory=Counter)
    paired: int = 0


def _classify(row: dict, *, provider: str, owned: frozenset[str], secret: str) -> Handling | None:
    if row.get("account_type") in ("loan", "overdraft"):
        return Handling(kind="loan", reason="Recorded on the lender’s ledger")
    key = extract_key(provider=provider, description=row["description"], direction=row["direction"], secret=secret)
    return classify_row(
        provider=provider,
        description=row["description"],
        direction=row["direction"],
        key=key,
        owned_providers=owned,
        sub_ledger_role=row.get("sub_ledger_role"),
    )


def _is_untouched(row: dict) -> bool:
    return (
        row["handled_as"] is None
        and not row["handling_dismissed"]
        and not row["is_transfer"]
        and float(row["allocated"] or 0) == 0
    )


def _waiting_allocation(row: dict, *, reason_id: UUID, handling: Handling) -> dict:
    return {
        "transaction_id": row["id"],
        "transfer_reason_id": reason_id,
        "source_description": handling.target_provider,
        "amount": float(row["amount"]),
        "currency": row["currency"],
    }


def _sacco_move(row: dict, handling: Handling, savings_side_of: dict, spending_side_of: dict) -> Handling:
    """The reason each side of a paired move inside a SACCO shows."""
    if row["id"] in savings_side_of:
        name = savings_side_of[row["id"]]["sub_ledger_name"]
        reason = f"Moved to your {name}" if row["direction"] == "out" else f"Moved from your {name}"
        return Handling(kind="transfer", reason=reason)
    if row["id"] in spending_side_of:
        name = spending_side_of[row["id"]]["sub_ledger_name"]
        reason = f"Into your savings from {name}" if row["direction"] == "in" else f"Out of your savings to {name}"
        return Handling(kind="saving", reason=reason)
    return handling


async def handle_import(conn: asyncpg.Connection, *, statement_import: dict, secret: str) -> HandleResult | None:
    """statement_import: id, account_id, provider, user_id, period_start,
    period_end. Returns None when the import was already handled."""
    locked = await lock_import(conn, import_id=statement_import["id"])
    if locked is None or locked["handled_at"] is not None:
        return None
    user_id, provider = statement_import["user_id"], statement_import["provider"]
    rows = await get_import_rows(
        conn,
        import_id=statement_import["id"],
        account_id=statement_import["account_id"],
        period_start=statement_import["period_start"],
        period_end=statement_import["period_end"],
    )
    owned = frozenset(await get_owned_providers(conn, user_id=user_id))
    # ab-169: rows landing in a closed period arrive not allocated.
    closed = await closed_ids(conn, [row["id"] for row in rows])
    planned = [
        (row, handling)
        for row in rows
        if row["id"] not in closed
        and _is_untouched(row)
        and (handling := _classify(row, provider=provider, owned=owned, secret=secret))
    ]
    # ab-259: a move inside a SACCO shows on both sub-ledgers. Saving is
    # counted on the savings side; the withdrawable side is a transfer.
    sacco_pairs = plan_saving_pairs([row for row, h in planned if h.kind == "saving"])
    savings_side_of = {spending["id"]: savings for spending, savings in sacco_pairs}
    spending_side_of = {savings["id"]: spending for spending, savings in sacco_pairs}
    planned = [(row, _sacco_move(row, h, savings_side_of, spending_side_of)) for row, h in planned]

    result = HandleResult(counts=Counter(h.kind for _, h in planned))
    await _apply_handling(conn, user_id=user_id, planned=planned, savings_side_of=savings_side_of)
    for spending, savings in sacco_pairs:
        await set_transfer_group(conn, group_id=uuid4(), ids=[spending["id"], savings["id"]])

    result.paired = await pair_transfers(conn, user_id=user_id, secret=secret, owned=owned)
    result.paired += await pair_hand_filed_transfers(conn, user_id=user_id)
    await mark_import_handled(conn, import_id=statement_import["id"])
    return result


async def _apply_handling(
    conn: asyncpg.Connection, *, user_id: UUID, planned: list[tuple[dict, Handling]], savings_side_of: dict
) -> None:
    """Marks each planned row handled and gives it its allocation."""
    counts = Counter(h.kind for _, h in planned)
    if planned:
        names = sorted({h.category for _, h in planned if h.category})
        categories = await create_categories(conn, user_id=user_id, categories=[(n, "expense") for n in names])
        category_ids = {c["name"].lower(): c["id"] for c in categories}
        reason_id = (
            await get_or_create_transfer_reason(conn, user_id=user_id, name=BETWEEN_MY_ACCOUNTS)
            if counts["transfer"]
            else None
        )
        await set_handled(
            conn,
            transaction_ids=[row["id"] for row, _ in planned],
            kinds=[h.kind for _, h in planned],
            reasons=[h.reason for _, h in planned],
        )
        allocations = []
        for row, h in planned:
            if float(row["amount"]) <= 0:
                continue  # e.g. a loan request: nothing to reconcile
            if h.kind == "transfer" and row["id"] in savings_side_of:
                allocations.append({
                    "transaction_id": row["id"],
                    "transfer_reason_id": reason_id,
                    "source_account_id": row["account_id"],
                    "amount": float(row["amount"]),
                    "currency": row["currency"],
                })
            elif h.kind == "transfer":
                allocations.append(_waiting_allocation(row, reason_id=reason_id, handling=h))
            else:
                allocations.append({
                    "transaction_id": row["id"],
                    "category_id": category_ids[h.category.lower()] if h.category else None,
                    "amount": float(row["amount"]),
                    "currency": row["currency"],
                })
        await insert_handled_allocations(conn, allocations=allocations)


async def rehandle_sub_ledger(conn: asyncpg.Connection, *, user_id: UUID, sub_ledger_id: UUID, secret: str) -> int:
    """ab-288: after a sub-ledger's role (Holds) changes, its rows nobody
    has touched are handled again under the new role - e.g. deposits on a
    sub-ledger fixed to Locked deposits become saving. Rows the user filed,
    edited or marked "Not ...", and paired transfers, are left alone.
    Returns how many rows changed."""
    rows = await get_rehandle_rows(conn, user_id=user_id, sub_ledger_id=sub_ledger_id)
    if rows:
        # ab-169: rows in a closed period keep how they were filed.
        closed = await closed_ids(conn, [row["id"] for row in rows])
        rows = [row for row in rows if row["id"] not in closed]
    if not rows:
        return 0
    owned = frozenset(await get_owned_providers(conn, user_id=user_id))
    changed, planned = [], []
    for row in rows:
        handling = _classify(row, provider=row["provider"], owned=owned, secret=secret)
        if (handling.kind if handling else None) == row["handled_as"]:
            continue
        changed.append(row["id"])
        if handling:
            planned.append((row, handling))
    if changed:
        await delete_allocations(conn, transaction_ids=changed)
        await set_handled(conn, transaction_ids=changed, kinds=[None] * len(changed), reasons=[None] * len(changed))
        await _apply_handling(conn, user_id=user_id, planned=planned, savings_side_of={})
    return len(changed)


async def pair_transfers(
    conn: asyncpg.Connection, *, user_id: UUID, secret: str, owned: frozenset[str] | None = None
) -> int:
    """Pairs every waiting transfer leg of the user's that now has its
    other leg (either upload order). Returns how many pairs were made."""
    legs = await get_waiting_transfer_legs(conn, user_id=user_id)
    if not legs:
        return 0
    if owned is None:
        owned = frozenset(await get_owned_providers(conn, user_id=user_id))

    def with_target(row: dict) -> dict:
        handling = _classify(row, provider=row["provider"], owned=owned, secret=secret)
        target = handling.target_provider if handling and handling.kind == "transfer" else None
        return {**row, "target_provider": target}

    legs = [leg for leg in map(with_target, legs) if leg["target_provider"]]
    if not legs:
        return 0
    window = timedelta(days=PAIR_WINDOW_DAYS)
    candidates = await get_pair_candidates(
        conn,
        user_id=user_id,
        amounts=sorted({float(leg["amount"]) for leg in legs}),
        from_date=min(leg["txn_date"] for leg in legs) - window,
        to_date=max(leg["txn_date"] for leg in legs) + window,
    )
    candidates = [with_target(c) if c["handled_as"] == "transfer" else c for c in candidates]
    pairs = plan_pairs(legs, candidates)
    if not pairs:
        return 0

    reason_id = await get_or_create_transfer_reason(conn, user_id=user_id, name=BETWEEN_MY_ACCOUNTS)
    for leg, other in pairs:
        out_leg, in_leg = (leg, other) if leg["direction"] == "out" else (other, leg)
        await link_transfer_pair(
            conn,
            group_id=uuid4(),
            ids=[out_leg["id"], in_leg["id"]],
            reasons=[f"Moved to your {in_leg['nickname']} account", f"Moved from your {out_leg['nickname']} account"],
        )
        await delete_allocations(conn, transaction_ids=[out_leg["id"], in_leg["id"]])
        await insert_handled_allocations(
            conn,
            allocations=[
                {
                    "transaction_id": this["id"],
                    "transfer_reason_id": reason_id,
                    "source_account_id": that["account_id"],
                    "amount": float(this["amount"]),
                    "currency": this["currency"],
                }
                for this, that in ((out_leg, in_leg), (in_leg, out_leg))
                if float(this["amount"]) > 0
            ],
        )
    return len(pairs)


async def undo_handling(conn: asyncpg.Connection, *, transaction_id: UUID, user_id: UUID, secret: str) -> list[UUID]:
    """"Not a charge / loan / transfer": the row goes back to the review
    and is never handled or paired again. A paired transfer's other leg
    goes back to waiting when it is a transfer by itself (e.g. "TRF TO
    M-PESA"), else back to the review too. Returns the rows back in review."""
    row = await get_handled_transaction(conn, transaction_id=transaction_id, user_id=user_id)
    if row is None:
        raise HandlingRejected(404, "Transaction not found")
    if row["handled_as"] is None:
        raise HandlingRejected(409, "This row wasn't handled automatically")
    await assert_open(conn, [row["id"]])
    await delete_allocations(conn, transaction_ids=[row["id"]])
    await dismiss_handling(conn, transaction_id=row["id"])
    back_in_review = [row["id"]]

    other_id = row["paired_transaction_id"]
    if other_id is not None and await _release_other_leg(conn, other_id=other_id, user_id=user_id, secret=secret):
        back_in_review.append(other_id)
    return back_in_review


async def _release_other_leg(conn: asyncpg.Connection, *, other_id: UUID, user_id: UUID, secret: str) -> bool:
    """Unpairs the other side of a transfer: back to waiting when it is a
    transfer by itself, a saving when it is one, else back to the review
    (returns True)."""
    other = await get_handled_transaction(conn, transaction_id=other_id, user_id=user_id)
    # ab-169: the other side changes too, so it must be open as well.
    await assert_open(conn, [other_id])
    await unlink_transfer(conn, transaction_ids=[other_id])
    if other["handled_as"] is None:
        # ab-285: a row the user filed by hand keeps their choice.
        return False
    await delete_allocations(conn, transaction_ids=[other_id])
    owned = frozenset(await get_owned_providers(conn, user_id=user_id))
    handling = _classify(other, provider=other["provider"], owned=owned, secret=secret)
    if handling and handling.kind == "saving":
        # ab-259: the other side of a move inside a SACCO stays saving.
        await set_handled(conn, transaction_ids=[other_id], kinds=["saving"], reasons=[handling.reason])
        if float(other["amount"]) > 0:
            await insert_handled_allocations(
                conn,
                allocations=[{
                    "transaction_id": other_id,
                    "amount": float(other["amount"]),
                    "currency": other["currency"],
                }],
            )
    elif handling and handling.kind == "transfer":
        await set_handled(conn, transaction_ids=[other_id], kinds=["transfer"], reasons=[handling.reason])
        if float(other["amount"]) > 0:
            reason_id = await get_or_create_transfer_reason(conn, user_id=user_id, name=BETWEEN_MY_ACCOUNTS)
            await insert_handled_allocations(
                conn, allocations=[_waiting_allocation(other, reason_id=reason_id, handling=handling)]
            )
        await pair_transfers(conn, user_id=user_id, secret=secret, owned=owned)
    else:
        await set_handled(conn, transaction_ids=[other_id], kinds=[None], reasons=[None])
        return True
    return False


async def pair_hand_filed_transfers(conn: asyncpg.Connection, *, user_id: UUID) -> int:
    """ab-285: rows the user filed by hand as a Funds transfer from/to one
    of their accounts pair with the matching row on that account, in
    either upload order, so the move is never counted twice. The user's
    own reason stays; the other side becomes a handled transfer - unless
    it's handled as saving on a deposits / shares sub-ledger (ab-293),
    which keeps its handling and is only linked."""
    legs = await get_hand_filed_legs(conn, user_id=user_id)
    if not legs:
        return 0
    window = timedelta(days=PAIR_WINDOW_DAYS)
    candidates = await get_hand_pair_candidates(
        conn, user_id=user_id,
        account_ids=sorted({leg["source_account_id"] for leg in legs}, key=str),
        amounts=sorted({float(leg["amount"]) for leg in legs}),
        from_date=min(leg["txn_date"] for leg in legs) - window,
        to_date=max(leg["txn_date"] for leg in legs) + window,
    )
    pairs = plan_hand_pairs(legs, candidates)
    if not pairs:
        return 0
    reason_id = None
    for leg, other in pairs:
        if other.get("handled_as") == "saving":
            # ab-293: the savings side keeps its handling (it's what counts).
            await set_transfer_group(conn, group_id=uuid4(), ids=[leg["id"], other["id"]])
            continue
        if reason_id is None:
            reason_id = await get_or_create_transfer_reason(conn, user_id=user_id, name=BETWEEN_MY_ACCOUNTS)
        moved = "Moved to" if other["direction"] == "out" else "Moved from"
        await link_hand_pair(conn, group_id=uuid4(), leg_id=leg["id"], other_id=other["id"],
                             other_reason=f"{moved} your {leg['nickname']} account")
        await delete_allocations(conn, transaction_ids=[other["id"]])
        if float(other["amount"]) > 0:
            await insert_handled_allocations(conn, allocations=[{
                "transaction_id": other["id"], "transfer_reason_id": reason_id,
                "source_account_id": leg["account_id"], "amount": float(other["amount"]),
                "currency": other["currency"],
            }])
    return len(pairs)


async def unpair_hand_filed(
    conn: asyncpg.Connection, *, user_id: UUID, transaction_ids: list[UUID], secret: str
) -> list[UUID]:
    """Undoing a hand-filed transfer (ab-285) unpairs it; the other side
    goes back to waiting or to the review. Returns the other sides back
    in review."""
    back = []
    for pair in await get_hand_paired(conn, transaction_ids=transaction_ids):
        await unlink_transfer(conn, transaction_ids=[pair["id"]])
        if await _release_other_leg(conn, other_id=pair["other_id"], user_id=user_id, secret=secret):
            back.append(pair["other_id"])
    return back


async def change_handled_category(
    conn: asyncpg.Connection, *, transaction_id: UUID, user_id: UUID, category_id: UUID,
    loan_id: UUID | None = None, loan_role: LoanRole | None = None, change_loan: bool = False,
    money_plan_entry_id: UUID | None = None, change_plan_entry: bool = False, secret: str = "",
) -> dict:
    """Files a handled charge or loan row under another of the user's
    categories. The row stays handled."""
    row = await get_handled_transaction(conn, transaction_id=transaction_id, user_id=user_id)
    if row is None:
        raise HandlingRejected(404, "Transaction not found")
    if row["handled_as"] not in ("charge", "loan"):
        raise HandlingRejected(409, "Only a handled charge or loan row can be given another category")
    category = await get_category(conn, category_id=category_id, user_id=user_id)
    if category is None:
        raise HandlingRejected(404, "Category not found")
    if not change_loan:
        loan_id, loan_role = row.get("loan_id"), row.get("loan_role")
    if loan_id:
        loan = (await owned_loans(conn, user_id, {loan_id}))[loan_id]
        validate_link(loan, loan_role, row, retained=row.get("loan_id") == loan_id)
        validate_category(loan_role, category)
    if category["type"] != CATEGORY_TYPE_FOR_DIRECTION[row["direction"]]:
        raise HandlingRejected(422, "The category's type doesn't match the row's direction")
    if float(row["amount"]) <= 0:
        raise HandlingRejected(422, "A zero-amount row can't be categorised")
    if not change_plan_entry:
        money_plan_entry_id = row.get("money_plan_entry_id")
    if money_plan_entry_id is not None:
        try:
            await validate_plan_entry_link(
                conn, user_id=user_id, entry_id=money_plan_entry_id, transactions=[row],
                kind=split_link_kind(row, category=category, loan_role=loan_role), loan_id=loan_id,
            )
        except AllocationRejected:
            if change_plan_entry:
                raise
            money_plan_entry_id = None
    await assert_open(conn, [row["id"]])
    await delete_allocations(conn, transaction_ids=[row["id"]])
    await insert_handled_allocations(
        conn,
        allocations=[{
            "transaction_id": row["id"],
            "category_id": category["id"],
            **({"loan_id": loan_id, "loan_role": loan_role} if loan_id else {}),
            "amount": float(row["amount"]),
            "currency": row["currency"],
            **({"money_plan_entry_id": money_plan_entry_id} if money_plan_entry_id else {}),
        }],
    )
    if change_loan and loan_role == "repayment" and loan_id:
        directory = await get_directory(conn)
        key = extract_key(provider=row["provider"], description=row["description"], direction=row["direction"],
                          secret=secret)
        if identity := rule_key(key, directory):
            kind, value, provider = identity
            await set_preferred_rules(conn, user_id=user_id, preferences=[{
                "key_kind": kind, "key_value": value, "provider": provider, "account_hash": key.account_hash,
                "direction": row["direction"], "category_id": category_id, "amount": row["amount"], "loan_id": loan_id,
            }])
    if change_loan:
        await conn.execute("UPDATE transactions SET handling_accepted_at = now() WHERE id = $1", row["id"])
    return {
        "transaction_id": row["id"], "category_id": category["id"], "category_name": category["name"],
        "money_plan_entry_id": money_plan_entry_id,
    }


async def handle_import_by_id(pool: asyncpg.Pool, *, import_id: UUID, secret: str) -> HandleResult | None:
    """Runs handle_import in its own transaction for a parsed import that
    hasn't been reviewed or handled yet. Reviewed imports are left as the
    user finished them."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            statement_import = await get_import_to_handle(conn, import_id=import_id)
            if (
                statement_import is None
                or statement_import["status"] != "parsed"
                or statement_import["reviewed_at"] is not None
                or statement_import["handled_at"] is not None
            ):
                return None
            return await handle_import(conn, statement_import=statement_import, secret=secret)
