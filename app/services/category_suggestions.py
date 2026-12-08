"""Category suggestions for a statement import's preview (ab-253).

Pure functions: the endpoint loads rows, the user's rules, the approved
shared list and the user's categories, and this module decides what to
suggest. Nothing is written here.

Order, first hit wins:
  1. your_rule       the user's own memory for this key (user_category_rules)
  2. this_statement  a category the user already gave the same key in this
                     same import
  3. others          what most users chose for this Till/Paybill or business
                     name, once SHARED_MIN_VOTERS+ distinct users voted and
                     one category clearly leads (no admin gate, 2026-11-10);
                     overrides the shared list
  4. directory       an approved shared-list merchant (starter or admin)
  5. keyword         a meaningful word in the description (ab-290, see
                     description_keywords): the user's own choice for it,
                     else what 3+ users agreed on, else the list's category
Shared categories (3-5) are mapped by NAME to the user's own category,
or suggested as a new category when the user has none by that name.
(AI suggestions, ab-256, will slot in after 5.)
"""

import hashlib
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from app.services.ai_categories import with_ai
from app.services.merchant_keys import RowKey, extract_key, person_display, phone_numbers

if TYPE_CHECKING:
    from app.services.ai_categories import AiContext
    from app.services.description_keywords import Keyword, KeywordContext

CATEGORY_TYPE_FOR_DIRECTION = {"out": "expense", "in": "income"}

# Distinct users who must have voted on a merchant before what they chose
# is suggested to anyone else.
SHARED_MIN_VOTERS = 3


# --- shared list ----------------------------------------------------------


def _compile_pattern(pattern: str) -> re.Pattern:
    """Whole-word match; '*' matches any run of characters (including a
    literal '*', as in card descriptors like 'UBER *EATS'). A word boundary
    is only enforced on an edge that is a letter or digit, so 'KFC-' still
    matches 'KFC-WESTGATE'."""
    pattern = pattern.upper().strip()
    parts = pattern.split("*")
    pieces = []
    for i, part in enumerate(parts):
        piece = re.escape(part.strip())
        # A space beside '*' becomes a word boundary rather than a literal
        # space, so 'A * B' matches 'A B' and 'GOOGLE *' not 'GOOGLEPLEX'.
        if i > 0 and part[:1] == " " and part.strip()[:1].isalnum():
            piece = r"(?<![A-Z0-9])" + piece
        if i < len(parts) - 1 and part[-1:] == " " and part.strip()[-1:].isalnum():
            piece += r"(?![A-Z0-9])"
        pieces.append(piece)
    body = ".*?".join(pieces)
    left = r"(?<![A-Z0-9])" if pattern[:1].isalnum() else ""
    right = r"(?![A-Z0-9])" if pattern[-1:].isalnum() else ""
    return re.compile(left + body + right)


@dataclass
class Merchant:
    id: UUID
    display_name: str
    category_name: str
    direction: str
    patterns: list[tuple[int, re.Pattern]] = field(default_factory=list)  # (specificity, regex)

    def text_score(self, text: str) -> int:
        """Length of this merchant's longest pattern found in text, 0 if none."""
        if not text:
            return 0
        return max((length for length, rx in self.patterns if rx.search(text)), default=0)


class Directory:
    """The shared payee list, matched in memory. One instance is cached per
    process and shared by every request (services.directory_cache, ab-300):
    read-only after from_rows - never mutate it or its Merchants."""

    def __init__(self, merchants: dict[UUID, Merchant], numbers: dict, blocked: set[tuple[str, str]]):
        self._merchants = merchants
        self._numbers = numbers  # (kind, value, direction) -> (merchant_id, requires_text)
        self._blocked = blocked

    @classmethod
    def from_rows(cls, rows: Iterable[dict], *, blocked: Iterable[dict]) -> "Directory":
        """rows: one per (approved merchant, key), as returned by
        repositories.category_suggestions.get_approved_directory."""
        merchants: dict[UUID, Merchant] = {}
        numbers = {}
        for r in rows:
            m = merchants.setdefault(
                r["merchant_id"],
                Merchant(r["merchant_id"], r["display_name"], r["category_name"], r["direction"]),
            )
            if r["key_kind"] == "name_pattern":
                m.patterns.append((len(r["key_value"].replace("*", "").strip()), _compile_pattern(r["key_value"])))
            else:
                numbers[(r["key_kind"], r["key_value"], r["direction"])] = (r["merchant_id"], r["requires_text"])
        return cls(merchants, numbers, {(b["number_kind"], b["number"]) for b in blocked})

    def is_blocked(self, number_kind: str | None, number: str | None) -> bool:
        return (number_kind, number) in self._blocked

    def merchant_for_number(self, number_kind: str, number: str, direction: str) -> Merchant | None:
        """The merchant a number alone identifies - not blocked, and not a
        number that only counts together with the merchant's name."""
        if (number_kind, number) in self._blocked:
            return None
        hit = self._numbers.get((number_kind, number, direction))
        if not hit or hit[1]:
            return None
        return self._merchants[hit[0]]

    def owns_number(self, number_kind: str, number: str, direction: str) -> bool:
        """The list already has this number as a key (alone or with text)."""
        return (number_kind, number, direction) in self._numbers

    def match(self, key: RowKey, direction: str) -> Merchant | None:
        if key.number and (key.number_kind, key.number) not in self._blocked:
            hit = self._numbers.get((key.number_kind, key.number, direction))
            if hit:
                merchant = self._merchants[hit[0]]
                if not hit[1] or merchant.text_score(key.match_text):
                    return merchant
        return self.match_text(key.match_text, direction)

    def match_text(self, text: str, direction: str) -> Merchant | None:
        """The merchant whose longest name pattern is found in text."""
        if not text:
            return None
        best, best_score = None, 0
        for m in self._merchants.values():
            if m.direction != direction:
                continue
            score = m.text_score(text)
            if score > best_score:
                best, best_score = m, score
        return best


# --- the user's own rules -------------------------------------------------


def rule_target(rule: dict) -> tuple:
    """What a rule files under: a category, or a transfer reason (ab-285)."""
    if rule.get("transfer_reason_id") is not None:
        return ("transfer", rule["transfer_reason_id"])
    return ("category", rule["category_id"])


def pick_rule(rules: list[dict], *, account_hash: str | None, amount: float) -> dict | None:
    """rules: the user's rules for one key and direction, one per category.

    Same account reference first. A different (or no) account on a
    Paybill the user has used for several categories gives nothing - e.g.
    a bank Paybill used for both rent and school fees. Otherwise the most
    used category, ties broken by the closest average amount; still tied
    means no suggestion rather than a coin toss. Before that, categories
    used at clearly different amounts pick by amount (ab-292)."""
    if not rules:
        return None
    same_account = [r for r in rules if account_hash and r["account_hash"] == account_hash]
    if same_account:
        rules = same_account
    elif len({rule_target(r) for r in rules}) > 1 and any(r["account_hash"] for r in rules):
        return None

    totals: dict = {}
    for r in rules:
        t = totals.setdefault(rule_target(r), {"rule": r, "times_used": 0, "amount_sum": 0.0, "amount_n": 0})
        t["times_used"] += r["times_used"]
        if r["avg_amount"] is not None:
            t["amount_sum"] += float(r["avg_amount"]) * r["times_used"]
            t["amount_n"] += r["times_used"]
    by_amount = _nearest_by_amount(list(totals.values()), amount)
    if by_amount is not None:
        return by_amount["rule"]
    ranked = sorted(totals.values(), key=lambda t: t["times_used"], reverse=True)
    top = [t for t in ranked if t["times_used"] == ranked[0]["times_used"]]
    if len(top) == 1:
        return top[0]["rule"]

    def distance(t):
        avg = t["rule"]["avg_amount"]
        return abs(float(avg) - float(amount)) if avg is not None else None

    distances = [(distance(t), t) for t in top]
    if any(d is None for d, _ in distances):
        return None
    distances.sort(key=lambda dt: dt[0])
    if distances[0][0] == distances[1][0]:
        return None
    return distances[0][1]["rule"]


# A category steers by amount only once it was used this often (ab-292).
AMOUNT_MIN_USES = 2
# ...its typical amount is at least this many times the next one's...
AMOUNT_MIN_RATIO = 2.0
# ...and the line is clearly nearer it: this much closer, as a ratio.
AMOUNT_MIN_MARGIN = math.log(1.5)


def _nearest_by_amount(totals: list[dict], amount: float) -> dict | None:
    """ab-292: a payee filed under several categories at clearly different
    amounts (e.g. Vegetables ~400, Shopping ~6,000 at one supermarket)
    gets the category whose typical amount is nearest the line's. Distance
    is by ratio (log), so 350 vs 400 counts the same as 5,250 vs 6,000.
    Anything less clear returns None and the most-used rule decides."""
    if amount is None or float(amount) <= 0:
        return None
    usable = [
        (math.log(t["amount_sum"] / t["amount_n"]), t)
        for t in totals
        if t["times_used"] >= AMOUNT_MIN_USES and t["amount_n"] and t["amount_sum"] > 0
    ]
    if len(usable) < 2:
        return None
    here = math.log(float(amount))
    usable.sort(key=lambda lt: abs(lt[0] - here))
    (log1, first), (log2, _) = usable[0], usable[1]
    if abs(log1 - log2) < math.log(AMOUNT_MIN_RATIO):
        return None
    if abs(log2 - here) - abs(log1 - here) < AMOUNT_MIN_MARGIN:
        return None
    return first


# --- the preview ----------------------------------------------------------


def extract_keys(rows: list[dict], *, provider: str, secret: str) -> dict[UUID, RowKey]:
    return {
        r["id"]: extract_key(provider=provider, description=r["description"], direction=r["direction"], secret=secret)
        for r in rows
    }


def rule_key(key: RowKey, directory: "Directory") -> tuple[str, str, str | None] | None:
    """(key_kind, key_value, provider) a user's rule for this row is stored
    under - the same for preview lookups and confirm learning.

    A blocked number (shared collection Paybill like 222222 eCitizen)
    never keys a rule on its own: the rule uses the row's name instead,
    so one eCitizen payment doesn't decide every other one. provider is
    kept for reference keys only."""
    if not key.kind:
        return None
    if key.kind in ("paybill", "till") and directory.is_blocked(key.number_kind, key.number):
        return ("name", key.name, None) if key.name else None
    return (key.kind, key.value, key.provider if key.kind == "reference" else None)


def rule_keys_for(key: RowKey, directory: "Directory") -> list[tuple[str, str, str | None]]:
    """Every rule key a row's remembered choices may sit under: its own,
    and for a person, the key it had before ab-341 (read only - new
    choices are saved under the row's own key)."""
    rk = rule_key(key, directory)
    if not rk:
        return []
    keys = [rk]
    if key.legacy_value and key.legacy_provider:
        keys.append(("reference", key.legacy_value, key.legacy_provider))
    return keys


def rule_lookup_pairs(keys: Iterable[RowKey], directory: "Directory") -> list[tuple[str, str]]:
    """Distinct (key_kind, key_value) pairs to fetch the user's rules for."""
    pairs = {(rk[0], rk[1]) for k in keys for rk in rule_keys_for(k, directory)}
    return sorted(pairs)


def vote_keys(key: RowKey, direction: str, directory: "Directory") -> tuple[tuple | None, tuple | None]:
    """(name_key, number_key) a row votes under and reads others' votes by -
    the same for confirm (votes) and preview (others).

    name_key   ('name', business name, direction): business-looking names only
    number_key (kind, number, direction): a Paybill/Till that isn't blocked,
               on a business-looking or nameless row
    A Till under a person's name, and reference rows (transfers, NCBA
    account references), never vote or read votes."""
    if not key.kind or key.kind == "reference":
        return None, None
    name_key = ("name", key.name, direction) if key.is_business and key.name else None
    number_key = (
        (key.number_kind, key.number, direction)
        if key.number
        and not directory.is_blocked(key.number_kind, key.number)
        and (key.is_business or not key.name)
        else None
    )
    return name_key, number_key


def shared_vote_lookups(
    rows: list[dict], keys: dict[UUID, RowKey], directory: "Directory"
) -> tuple[list[tuple], list[tuple]]:
    """Distinct (name_keys, number_keys) to load vote totals for."""
    names, numbers = set(), set()
    for row in rows:
        name_key, number_key = vote_keys(keys[row["id"]], row["direction"], directory)
        if name_key:
            names.add(name_key)
        if number_key:
            numbers.add(number_key)
    return sorted(names), sorted(numbers)


def pick_shared(votes: list[dict]) -> str | None:
    """votes: [{category_name, users}] for one merchant. The category most
    distinct users chose, once SHARED_MIN_VOTERS+ voted and it clearly
    leads (a tie, or nobody agreeing, gives nothing - so one person's own
    category name never spreads)."""
    if sum(v["users"] for v in votes) < SHARED_MIN_VOTERS:
        return None
    ranked = sorted(votes, key=lambda v: v["users"], reverse=True)
    if ranked[0]["users"] < 2 or (len(ranked) > 1 and ranked[1]["users"] == ranked[0]["users"]):
        return None
    return ranked[0]["category_name"]


def pick_payee_category(
    vote_lists: Iterable[list[dict]], find_listed: Callable[[], "Merchant | None"]
) -> tuple[str, Literal["users", "list"], "Merchant | None"] | None:
    """What everyone gets suggested for a payee from shared data - the one
    rule the preview ("others" then "directory") and the admin merchant
    list (ab-304) both use.

    vote_lists: per-key vote totals in the order the preview reads them
    (Paybill/Till first, then business name). The first key where users
    clearly agree (pick_shared) wins over the list; otherwise the listed
    merchant's category. find_listed is only called when users don't
    decide, so the preview's text match runs no more often than before.
    Returns (category_name, "users" | "list", listed merchant) or None."""
    for votes in vote_lists:
        chosen = pick_shared(votes)
        if chosen:
            return chosen, "users", None
    merchant = find_listed()
    if merchant:
        return merchant.category_name, "list", merchant
    return None


# --- shared Till/Paybill -> name learning (ab-253 PR 4) ---------------------

LEARNED_NAME_MIN_USERS = 1  # the name is printed by Safaricom, not chosen by the user
KEY_GROWTH_MIN_USERS = 3  # before a number is added to a listed merchant


def _is_number_key(key: RowKey) -> bool:
    return key.kind in ("paybill", "till") and bool(key.number)


def name_sightings(rows: list[dict], keys: dict[UUID, RowKey], directory: Directory) -> list[dict]:
    """Number -> name pairs a confirm records for this user: rows printing a
    Paybill/Till with a business name (business-looking, or a name on the
    list). Never person-named Tills, blocked numbers, references, or names
    this row only borrowed. One per number+direction - the latest name."""
    seen: dict[tuple, tuple] = {}
    for row in rows:
        key, direction = keys[row["id"]], row["direction"]
        if not _is_number_key(key) or not key.name or key.name_learned:
            continue
        if directory.is_blocked(key.number_kind, key.number):
            continue
        if not (key.is_business or directory.match_text(key.name, direction)):
            continue
        k = (key.number_kind, key.number, direction)
        if k not in seen or row["txn_date"] >= seen[k][0]:
            seen[k] = (row["txn_date"], key.name)
    return [{"number_kind": k[0], "number": k[1], "direction": k[2], "name": name} for k, (_, name) in seen.items()]


def _wants_learned_name(key: RowKey, direction: str, directory: Directory) -> bool:
    return (
        _is_number_key(key)
        and not key.name
        and not directory.is_blocked(key.number_kind, key.number)
        and not directory.owns_number(key.number_kind, key.number, direction)
    )


def learned_name_lookups(rows: list[dict], keys: dict[UUID, RowKey], directory: Directory) -> list[tuple]:
    """(number_kind, number, direction) of rows showing only a number the
    list doesn't know - the ones that can borrow a learned name."""
    return sorted({
        (keys[r["id"]].number_kind, keys[r["id"]].number, r["direction"])
        for r in rows
        if _wants_learned_name(keys[r["id"]], r["direction"], directory)
    })


def pick_learned_name(names: list[dict]) -> dict | None:
    """names: [{name, users, last_seen}] for one number. The name the most
    distinct users saw; a tie goes to the most recently seen."""
    if not names:
        return None
    top = max(names, key=lambda n: (n["users"], n["last_seen"]))
    return top if top["users"] >= LEARNED_NAME_MIN_USERS else None


def apply_learned_names(
    rows: list[dict], keys: dict[UUID, RowKey], learned: dict[tuple, list[dict]], directory: Directory
) -> dict[UUID, RowKey]:
    """New keys with learned names filled in. The row's rule identity
    (kind/value) is unchanged, so the user's own memory isn't affected;
    the name drives display, list matching and name votes."""
    out = dict(keys)
    for row in rows:
        key, direction = keys[row["id"]], row["direction"]
        if not _wants_learned_name(key, direction, directory):
            continue
        top = pick_learned_name(learned.get((key.number_kind, key.number, direction), []))
        if top:
            out[row["id"]] = replace(key, name=top["name"], match_text=top["name"], is_business=True, name_learned=True)
    return out


def plan_key_growth(learned: dict[tuple, list[dict]], directory: Directory) -> list[dict]:
    """Numbers to add to a listed merchant: KEY_GROWTH_MIN_USERS+ distinct
    users saw it under a top name matching that merchant, and the list
    doesn't already own (or block) the number."""
    out = []
    for (kind, number, direction), names in sorted(learned.items()):
        top = pick_learned_name(names)
        if not top or top["users"] < KEY_GROWTH_MIN_USERS:
            continue
        if directory.is_blocked(kind, number) or directory.owns_number(kind, number, direction):
            continue
        merchant = directory.match_text(top["name"], direction)
        if merchant:
            out.append({"merchant_id": merchant.id, "direction": direction, "key_kind": kind, "key_value": number})
    return out


def group_key(key: RowKey, direction: str) -> str | None:
    """Opaque id shared by rows the UI should treat as the same payee
    (pick a category for one, offer it for the rest). Hashed so names,
    numbers and references don't appear in it."""
    if not key.kind:
        return None
    raw = "|".join([key.kind, key.value or "", key.provider or "", key.account_hash or "", direction])
    return "g:" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def _is_open(row: dict) -> bool:
    # ab-281: rows handled at import (charges, loans, own transfers) aren't
    # asked about, even when nothing could be allocated (a zero-amount row).
    return not row["is_transfer"] and not row.get("handled_as") and float(row["allocated"] or 0) == 0


def build_handled_rows(rows: list[dict], *, categories: list[dict]) -> list[dict]:
    """The import's rows handled at import, with why (ab-281), for the
    review's Handled tab. Only ever shown to the importer."""
    names = {c["id"]: c["name"] for c in categories}
    return [
        {
            "transaction_id": row["id"],
            "txn_date": row["txn_date"],
            "amount": float(row["amount"]),
            "currency": row["currency"],
            "direction": row["direction"],
            "description": row["description"],
            "handled_as": row["handled_as"],
            "suggested_loan": row.get("suggested_loan"),
            "reason": row["handled_reason"],
            "category_name": names.get(row.get("category_id")),
            "paired_transaction_id": row.get("paired_transaction_id"),
            "paired_txn_date": row.get("paired_txn_date"),
            "paired_account_nickname": row.get("paired_account_nickname"),
        }
        for row in rows
        if row.get("handled_as")
    ]


def build_preview_rows(
    rows: list[dict],
    *,
    keys: dict[UUID, RowKey],
    rules: list[dict],
    directory: Directory,
    categories: list[dict],
    shared_votes: dict[tuple, list[dict]] | None = None,
    keywords: "KeywordContext | None" = None,
    reasons: list[dict] | None = None,
    owner: dict | None = None,
    ai: "AiContext | None" = None,
) -> list[dict]:
    """rows: every transaction in the import, each with its allocated
    total and (when its allocations use exactly one category) category_id.
    shared_votes: vote totals keyed by vote_keys() tuples.
    keywords: description keywords (ab-290), the last source before AI.
    reasons: the user's transfer reasons (id, name, direction), so a
    remembered or suggested transfer can be named (ab-285).
    owner: the user's first_name, last_name and account_numbers, to spot
    money in sent by the user themselves (ab-285). Matched in memory only.
    ai: cached AI answers for business payees (ab-336), the last source; for
    a business payee it also replaces a keyword's guess it disagrees with.
    Returns the open rows - nothing allocated yet, not a transfer - each
    with its suggestion or None."""
    shared_votes = shared_votes or {}
    reasons_by_id = {r["id"]: r for r in reasons or []}
    reasons_by_name = {r["name"].strip().lower(): r for r in reasons or []}
    by_id = {c["id"]: c for c in categories}
    by_name = {(c["name"].strip().lower(), c["type"]): c for c in categories}

    rules_by_key: dict[tuple, list[dict]] = {}
    for r in rules:
        rules_by_key.setdefault((r["key_kind"], r["key_value"], r["provider"], r["direction"]), []).append(r)

    # Categories already chosen in this import, per group.
    chosen: dict[str, Counter] = {}
    for row in rows:
        g = group_key(keys[row["id"]], row["direction"])
        if g and row["category_id"] and not _is_open(row):
            chosen.setdefault(g, Counter())[row["category_id"]] += 1

    out = []
    for row in rows:
        if not _is_open(row):
            continue
        key = keys[row["id"]]
        direction = row["direction"]
        wanted_type = CATEGORY_TYPE_FOR_DIRECTION[direction]
        g = group_key(key, direction)
        suggestion, label, known_as = None, None, None
        # A row showing only a number the list owns is named after that
        # merchant, whichever source the suggestion comes from.
        listed = _is_number_key(key) and not key.name and directory.merchant_for_number(
            key.number_kind, key.number, direction
        )
        if listed:
            known_as = listed.display_name

        rks = rule_keys_for(key, directory)
        if rks:
            candidates = [
                r for rk in rks for r in rules_by_key.get((*rk, direction), [])
                if (r["category_id"] in by_id and by_id[r["category_id"]]["type"] == wanted_type)
                or _reason_fits(reasons_by_id.get(r.get("transfer_reason_id")), direction)
            ]
            picked = pick_rule(candidates, account_hash=key.account_hash, amount=row["amount"])
            if picked:
                label = next((r["label"] for r in candidates if r["label"]), None)
                suggestion = (
                    _private_transfer(reasons_by_id[picked["transfer_reason_id"]], picked, row)
                    if picked.get("transfer_reason_id") is not None
                    else _existing(by_id[picked["category_id"]], "your_rule")
                )
                # A Paybill the user typed for a reference row names the
                # merchant for them, if the shared list knows it.
                typed = next((r.get("user_entered_paybill") for r in candidates if r.get("user_entered_paybill")), None)
                merchant = typed and directory.merchant_for_number("paybill", typed, direction)
                if merchant:
                    known_as = merchant.display_name
                    suggestion["merchant_name"] = merchant.display_name

        if suggestion is None and g in chosen:
            ranked = chosen[g].most_common(2)
            if len(ranked) == 1 or ranked[0][1] > ranked[1][1]:
                category = by_id.get(ranked[0][0])
                if category and category["type"] == wanted_type:
                    suggestion = _existing(category, "this_statement")

        # ab-347: money to or from one of the user's own M-Pesa numbers, in
        # either direction - Between my accounts, with that account as the
        # other side. Suggested only.
        if suggestion is None and owner:
            own_mpesa = _own_mpesa(row["description"], owner, row.get("account_id"))
            if own_mpesa is not None:
                suggestion = {**_transfer_named(BETWEEN_MY_ACCOUNTS, reasons_by_name, "own_account"),
                              "other_account_id": own_mpesa,
                              "other_account_name": (owner.get("account_names") or {}).get(own_mpesa)}

        # ab-285: money in sent by the user themselves (their own name, or
        # one of their account numbers) - a Funds transfer, suggested only.
        if suggestion is None and direction == "in" and owner and _from_owner(
            row["description"], owner, row.get("account_id")
        ):
            suggestion = _transfer_named(BETWEEN_MY_ACCOUNTS, reasons_by_name, "own_account")

        if suggestion is None:
            name_key, number_key = vote_keys(key, direction, directory)
            picked_shared = pick_payee_category(
                (shared_votes.get(k, []) for k in (number_key, name_key) if k),
                lambda: directory.match(key, direction),  # noqa: B023 - called right here
            )
            if picked_shared:
                category_name, picked_from, merchant = picked_shared
                suggestion = _shared(category_name, by_name, wanted_type,
                                     "others" if picked_from == "users" else "directory")
                if merchant:
                    suggestion["merchant_name"] = merchant.display_name

        # ab-290: meaningful words in the description (SALARY -> Salary;
        # dividends and interest, ab-259). Suggested, never filed alone.
        keyword = keywords.keywords.match(row["description"], direction) if keywords else None
        if suggestion is None and keyword:
            suggestion = _keyword_suggestion(keyword, keywords, by_id, by_name, wanted_type, reasons_by_name)

        if ai is not None:
            suggestion = with_ai(suggestion, ai.suggestion(key, direction, categories, row["description"]))

        out.append({
            "transaction_id": row["id"],
            "txn_date": row["txn_date"],
            "amount": row["amount"],
            "currency": row["currency"],
            "direction": direction,
            "description": row["description"],
            "display_name": _display_name(key, known_as, row["description"]),
            "label": label,
            "group_key": g,
            "key_kind": key.kind,
            "number_kind": key.number_kind,
            "number": key.number,
            "is_business": key.is_business,
            "is_transfer_hint": key.is_transfer_hint,
            "name_learned": key.name_learned,
            "row_kind": key.row_kind,
            "paid_with_overdraft": key.paid_with_overdraft,
            "suggestion": suggestion,
            # ab-345: nothing suggested yet and the AI's answer is missing,
            # so asking it again may help.
            "ai_missing": bool(suggestion is None and ai is not None
                               and ai.unanswered(key, direction, row["description"])),
            # Which keyword the description matched, for learning the
            # user's choice when they file the row.
            "keyword_match": (
                {"id": keyword.id, "category_name": keyword.category_name, "target": keyword.target}
                if keyword else None
            ),
        })
    return out


def _keyword_suggestion(
    keyword: "Keyword", ctx: "KeywordContext", by_id: dict, by_name: dict, wanted_type: str,
    reasons_by_name: dict | None = None,
) -> dict:
    """The user's own choice for the keyword, else what 3+ users agreed
    on, else the list's category. Transfer wording (ab-285) always
    suggests a Funds transfer."""
    from app.services.description_keywords import pick_shared_keyword

    if keyword.target == "transfer":
        suggestion = _transfer_named(keyword.category_name, reasons_by_name or {}, "keyword")
        suggestion["keyword"] = keyword.word
        return suggestion
    own = by_id.get(ctx.choices.get(keyword.id))
    if own and own["type"] == wanted_type:
        suggestion = _existing(own, "your_rule")
    elif shared := pick_shared_keyword(ctx.shared.get(keyword.id, [])):
        suggestion = _shared(shared, by_name, wanted_type, "others")
    else:
        suggestion = _shared(keyword.category_name, by_name, wanted_type, "keyword")
    suggestion["keyword"] = keyword.word
    return suggestion


def _display_name(key: RowKey, known_as: str | None, description: str | None) -> str:
    """The payee as the uploader sees it. Person rows show the statement
    text as printed (ab-269): only this user's preview carries it, and it
    never feeds a shared key. The user's own label travels separately in
    `label`, so the UI can show both."""
    statement_text = " ".join((description or "").split())
    if key.is_person:
        # ab-341: "JANE DOE · 254700000001" when the row names the person.
        return person_display(key.person_name, key.person_number) or statement_text or key.display
    return key.name or known_as or key.display or statement_text


def _shared(category_name: str, by_name: dict, wanted_type: str, source: str) -> dict:
    """A shared category name mapped to the user's own category (ignoring
    case, same type), or suggested as a new one."""
    category = by_name.get((category_name.strip().lower(), wanted_type))
    if category:
        return _existing(category, source)
    return {"category_id": None, "category_name": category_name.strip(), "is_new_category": True,
            "source": source, "merchant_name": None}


def _existing(category: dict, source: str) -> dict:
    return {
        "category_id": category["id"],
        "category_name": category["name"],
        "is_new_category": False,
        "source": source,
        "merchant_name": None,
    }


# --- Funds transfers (ab-285) ---------------------------------------------

BETWEEN_MY_ACCOUNTS = "Between my accounts"


def _reason_fits(reason: dict | None, direction: str) -> bool:
    return reason is not None and reason.get("direction") in (None, direction)


def _transfer(reason: dict, source: str) -> dict:
    """A Funds transfer suggestion under one of the user's reasons.
    category_name carries the reason's name so the review can show it."""
    return {"kind": "transfer", "transfer_reason_id": reason["id"], "category_id": None,
            "category_name": reason["name"], "is_new_category": False, "source": source, "merchant_name": None}


def _private_transfer(reason: dict, rule: dict, row: dict) -> dict:
    suggestion = _transfer(reason, "your_rule")
    if rule.get("other_account_id") and rule["other_account_id"] != row.get("account_id"):
        suggestion.update(other_account_id=rule["other_account_id"], other_account_name=rule.get("other_account_name"))
        if rule.get("other_sub_ledger_id"):
            suggestion["other_sub_ledger_id"] = rule["other_sub_ledger_id"]
    return suggestion


def _transfer_named(name: str, reasons_by_name: dict, source: str) -> dict:
    """By reason name; a reason the user doesn't have yet is created when
    the suggestion is approved."""
    reason = reasons_by_name.get(name.strip().lower())
    if reason:
        return _transfer(reason, source)
    return {"kind": "transfer", "transfer_reason_id": None, "category_id": None, "category_name": name.strip(),
            "is_new_category": False, "source": source, "merchant_name": None}


_DIGITS = re.compile(r"\d+")


def _own_mpesa(description: str | None, owner: dict, account_id: UUID | None = None) -> UUID | None:
    """ab-347: the user's M-Pesa account whose number (last 9 digits) is in
    the description - never the row's own account."""
    found = phone_numbers(description)
    if not found:
        return None
    for aid, tail in (owner.get("mpesa_numbers") or {}).items():
        if aid != account_id and tail in found:
            return aid
    return None


def _from_owner(description: str | None, owner: dict, account_id: UUID | None = None) -> bool:
    """The user's own first AND last name as whole words, or the number
    (6+ digits) of one of their *other* accounts, in the description.
    owner["account_numbers"]: {account id: digits}. ab-339: the row's own
    account number proves nothing - Co-op card lines print it on every
    card payment and refund."""
    text = (description or "").upper()
    if not text:
        return False
    first, last = (owner.get("first_name") or "").strip().upper(), (owner.get("last_name") or "").strip().upper()
    words = set(re.findall(r"[A-Z]+", text))
    if len(first) >= 2 and len(last) >= 2 and first in words and last in words:
        return True
    found = set(_DIGITS.findall(text))
    numbers = (owner.get("account_numbers") or {}).items()
    return any(n in found for aid, n in numbers if aid != account_id and n and len(n) >= 6)


def new_category_names(preview_rows: list[dict]) -> list[str]:
    """Distinct (ignoring case) names of categories the suggestions would
    create - for the "Includes K new categories: ..." line."""
    seen: dict[str, str] = {}
    for r in preview_rows:
        s = r["suggestion"]
        if s and s["is_new_category"]:
            seen.setdefault(s["category_name"].strip().lower(), s["category_name"].strip())
    return sorted(seen.values(), key=str.lower)
