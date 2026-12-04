from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import permutations
from typing import Literal, NotRequired, Protocol, TypedDict


# ab-325: the description of a fee a statement takes off the balance with
# no row of its own; the reader adds a row with it.
UNLISTED_CHARGE = "Transaction charge"


class ParsedTransaction(TypedDict):
    """One row a parser extracts from a statement file.

    Mirrors the transactions table's own columns (docs/schema.sql) so a
    parser's output can be inserted with no further shape translation,
    once ab-44 (write parsed transactions + update import status) exists
    to do that insert.
    """

    txn_date: date
    amount: float
    currency: str
    direction: Literal["in", "out"]
    counterparty: str | None
    description: str | None
    balance_after: float | None
    principal: NotRequired[float | None]
    interest: NotRequired[float | None]
    balance_owed: NotRequired[float]
    # Not a transactions column itself - written into the dedupe_hash
    # column by ab-44/ab-43. Only the parser understands its own
    # provider's reference-number format well enough to build a stable
    # fingerprint (see docs/provider-onboarding-runbook.md's per-provider
    # "Dedupe strategy" entries), so it's computed here rather than
    # downstream from generic fields alone.
    dedupe_hash: str


class StatementParser(Protocol):
    """Contract every per-provider parser (ab-39/ab-40/ab-115) must meet.

    Takes the original uploaded file's raw bytes (already password-
    unlocked - see app/services/statement_files.py) and returns every
    transaction it found, oldest first. A parser validates its own
    output against the statement's own stated opening balance before
    returning (ab-42's `validate_running_balance`, below) rather than
    surfacing that balance itself - nothing downstream of this contract
    needs it.
    """

    def __call__(self, content: bytes) -> list[ParsedTransaction]: ...


# Keyed by accounts.provider - an institution's name from the admin-managed
# institutions table (ab-294). Empty until ab-39/ab-40/ab-115 register a
# real parser for their provider(s).
PARSERS: dict[str, StatementParser] = {}


class StatementParseError(Exception):
    """A parser can't produce a trustworthy result - a required anchor
    (e.g. a stated opening balance) is missing, or a balance chain
    doesn't reconcile. Raised instead of silently guessing, so the
    worker (app/worker.py) can mark the import failed with a clear
    reason rather than persisting a wrong result once ab-44 exists.
    """


class RunningBalanceMismatch(StatementParseError):
    """A parsed statement's running balance didn't reconcile - replaying
    from the opening balance didn't match some row's own stated
    balance_after. Signals corrupted extraction, a bad row order, or a
    provider format that isn't correctly modeled yet.
    """


def validate_running_balance(transactions: list[ParsedTransaction], *, opening_balance: float) -> None:
    """Replays `transactions` (oldest first) against `opening_balance`
    and confirms each row's own stated `balance_after` reconciles.

    Only meaningful when at least one of amount/direction/balance_after
    is independently stated rather than derived from the others (see
    each parser's own comments) - see ab-42's ticket notes for why this
    is applied to the whole output for Equity Bank/NCBA/Mentor Sacco but
    only to same-timestamp clusters for M-Pesa (its "Balance" column
    isn't one continuous ledger across Fuliza-related entries).
    """
    for i, txn in enumerate(transactions):
        expected = _expected_balance(transactions, i, opening_balance)
        if txn["balance_after"] is None or abs(expected - txn["balance_after"]) > 0.01:
            stated = "no balance" if txn["balance_after"] is None else f"{txn['balance_after']:.2f}"
            raise RunningBalanceMismatch(
                f"Running balance mismatch at transaction {i + 1} ({txn['description'] or 'no description'}): "
                f"expected {expected:.2f}, statement shows {stated}"
            )


def balance_delta(txn: ParsedTransaction) -> float:
    """Interest is part of a loan payment, but only principal changes the debt."""
    if "balance_owed" in txn:
        return -(txn.get("principal") or 0.0)
    return txn["amount"] if txn["direction"] == "in" else -txn["amount"]


def _expected_balance(transactions: list[ParsedTransaction], i: int, opening_balance: float) -> float:
    """Row i's balance replayed from the row before's STATED balance (or the
    opening balance), so one bad row doesn't fail every row after it."""
    previous = opening_balance if i == 0 else transactions[i - 1]["balance_after"]
    if previous is None:
        previous = _expected_balance(transactions, i - 1, opening_balance)
    return round(previous + balance_delta(transactions[i]), 2)


def running_balance_failures(transactions: list[ParsedTransaction], *, opening_balance: float) -> list[int]:
    """Every row (0-based) whose stated balance doesn't follow from the row
    before it - the same rule as validate_running_balance, reporting all
    failures instead of raising on the first (ab-312; the mapping wizard's
    preview highlights them). A row with no balance counts as failing."""
    failures = []
    for i, txn in enumerate(transactions):
        expected = _expected_balance(transactions, i, opening_balance)
        if txn["balance_after"] is None or abs(expected - txn["balance_after"]) > 0.01:
            failures.append(i)
    return failures


def totals_failures(transactions: list[ParsedTransaction], *, total_in: float, total_out: float) -> list[str]:
    """For statements with no balance column: the rows' own money in and out
    against the statement's stated totals, to a cent."""
    got_in = round(sum(t["amount"] for t in transactions if t["direction"] == "in"), 2)
    got_out = round(sum(t["amount"] for t in transactions if t["direction"] == "out"), 2)
    failures = []
    if abs(got_in - total_in) > 0.01:
        failures.append("money in")
    if abs(got_out - total_out) > 0.01:
        failures.append("money out")
    return failures


@dataclass(frozen=True)
class BalanceCheck:
    # "descriptions" (ab-333): the balances add up but too many rows have
    # no description - the read put the rows' text in the wrong place.
    kind: Literal["running", "totals", "descriptions"]
    passed: bool
    failing_rows: list[int] = field(default_factory=list)
    message: str | None = None


def check_balances(
    transactions: list[ParsedTransaction],
    *,
    opening_balance: float | None,
    totals: tuple[float, float] | None,
    mode: Literal["running", "totals"] = "running",
) -> BalanceCheck:
    """ab-312: the proof a read is right. With a balance column, the running
    balance must reconcile from the opening balance; otherwise the rows must
    add up to the statement's stated totals. Nothing to check against, or no
    rows at all, is a failure - a read that can't be proven isn't trusted."""
    has_balances = any(t["balance_after"] is not None for t in transactions)
    if not transactions:
        return BalanceCheck(kind="running", passed=False, message="No transactions were found")
    if mode == "totals":
        # ab-313: the statement's own totals are the proof (its balance
        # column isn't one continuous ledger); nothing stated, no proof.
        has_balances = False
    if has_balances and opening_balance is not None:
        failing = running_balance_failures(transactions, opening_balance=opening_balance)
        if not failing:
            return BalanceCheck(kind="running", passed=True)
        rows = ", ".join(str(i + 1) for i in failing[:5])
        more = f" and {len(failing) - 5} more" if len(failing) > 5 else ""
        return BalanceCheck(
            kind="running",
            passed=False,
            failing_rows=failing,
            message=f"The balance doesn't add up at row {rows}{more}",
        )
    if totals is not None:
        failed = totals_failures(transactions, total_in=totals[0], total_out=totals[1])
        if not failed:
            return BalanceCheck(kind="totals", passed=True)
        return BalanceCheck(
            kind="totals", passed=False, message=f"The rows don't add up to the statement's total {' and '.join(failed)}"
        )
    return BalanceCheck(kind="running", passed=False, message="There's no balance or total to check the rows against")


def statement_period(transactions: list[ParsedTransaction]) -> tuple[date, date]:
    """The date range a batch of parsed transactions covers - written
    onto statement_imports.period_start/period_end once ab-44 flips an
    import to 'parsed'. Callers only call this once they have at least
    one transaction (an import with zero rows has nothing to derive a
    period from, and isn't this function's job to special-case).
    """
    dates = [txn["txn_date"] for txn in transactions]
    return min(dates), max(dates)


def derive_opening_balance(transactions: list[ParsedTransaction]) -> tuple[float | None, date | None]:
    """Recovers the statement's own stated opening balance (and the date
    it applied as of) from `transactions` (oldest first), for the book
    balance feature's balance-brought-forward anchor.

    validate_running_balance already guarantees a parser's own
    opening_balance replays exactly to every row's balance_after, so it's
    always safe to reverse it back out of the oldest transaction here -
    `opening_balance = first.balance_after -+ first.amount` - rather than
    threading a second value through every parser's return type. Returns
    (None, None) when there's nothing to anchor on: no transactions, or
    the oldest one has no balance_after (a manual-only account, or a
    provider whose statement doesn't state a running balance at all).
    """
    if not transactions or transactions[0]["balance_after"] is None:
        return None, None

    first = transactions[0]
    return round(first["balance_after"] - balance_delta(first), 2), first["txn_date"]


# ab-313: moved here from parsers/mpesa.py so the shared reader runs the
# same rule for profiles with resolve_first_tie. Clusters bigger than this
# are left alone (permutations grow factorially).
MAX_TIE_CLUSTER = 6


def self_consistent_order(
    cluster: list[ParsedTransaction],
) -> list[ParsedTransaction] | None:
    """Finds the one ordering of a same-timestamp cluster whose balance
    chain is internally self-consistent, when the cluster sits at the
    very start of the statement (no earlier row's balance to anchor to).

    Since there's no known prior balance, each candidate order's own
    first row is used to imply one (solving balance_after = implied +/-
    amount) - trivially satisfiable by any order on its own, so it adds
    no real signal for row 1. Every row after that must actually
    reconcile against the *previous row in that same candidate order*,
    which most permutations fail (confirmed against the real M-Pesa
    fixture: 5 of the 6 orderings of its one genuine 3-row tie fail this
    check, leaving exactly one - Disburse, Request, Repayment - matching
    the hand-verified answer in ab-42's ticket).

    Returns None (leave the original order alone) unless exactly one
    ordering passes - either 0 or >1 valid orderings means this
    technique can't distinguish the real order from noise here.
    """
    valid_orders = []
    for candidate in permutations(cluster):
        first = candidate[0]
        current = round(first["balance_after"] - balance_delta(first), 2)
        consistent = True
        for txn in candidate:
            expected = round(current + balance_delta(txn), 2)
            if txn["balance_after"] is None or abs(expected - txn["balance_after"]) > 0.01:
                consistent = False
                break
            current = txn["balance_after"]
        if consistent:
            valid_orders.append(list(candidate))

    return valid_orders[0] if len(valid_orders) == 1 else None


def resolve_leading_tie(
    parsed: list[tuple[datetime, ParsedTransaction]],
) -> list[tuple[datetime, ParsedTransaction]]:
    """Applies `self_consistent_order` to the statement's very first
    same-timestamp (full date+time, not just date) cluster only - see
    that function's docstring for why the technique isn't trustworthy
    for a cluster anywhere else in the file, since M-Pesa's Balance
    column isn't one continuous ledger around Fuliza-related entries,
    so an apparent match against some earlier row's balance is as
    likely coincidental as real.
    """
    if len(parsed) < 2:
        return parsed

    first_time = parsed[0][0]
    cluster_end = 1
    while cluster_end < len(parsed) and parsed[cluster_end][0] == first_time:
        cluster_end += 1
    if cluster_end < 2:
        return parsed

    if cluster_end > MAX_TIE_CLUSTER:
        return parsed
    resolved = self_consistent_order([txn for _, txn in parsed[:cluster_end]])
    if resolved is None:
        return parsed
    return [(first_time, txn) for txn in resolved] + parsed[cluster_end:]
