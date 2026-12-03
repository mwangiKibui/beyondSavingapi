"""Turns one statement row into the key category suggestions use (ab-253).

Pure functions, no I/O. Formats come from the real statements studied in
docs/research/kenya-merchants/parts/descriptor-formats.md.

A row gets one key:
  name       a cleaned-up business name (card payments, utilities, fees)
  paybill    a Paybill number seen on the row (M-Pesa shows it)
  till       a Buy Goods Till number
  reference  a keyed hash of something private: an NCBA account
             reference, or a person on the other side of a transfer.
             Only ever used for that user's own memory.
  None       nothing to learn from (Fuliza overdrafts, loan payouts,
             own-account transfers) - no suggestion.

Some keyless rows also get a row_kind (ab-260) so the review screen can
label them instead of offering a category: loan_payout (borrowed money
is not income), loan_request, overdraft_draw / overdraft_repayment
(Fuliza: the purchase it covered is already an expense) and loan_ledger
(a SACCO loan ledger's own rows - the repayment is counted once, on the
savings ledger).

is_business decides whether a row may use and vote into the shared list.
When unsure (e.g. a Till registered under a personal name) it is False:
private history still works, sharing doesn't.

Raw account references, phone numbers and person names never leave this
module except as a keyed hash (hash_value). The display label for an NCBA
reference row shows the reference, but only to that user, from their own
transaction text.
"""

import hashlib
import hmac
import re
from dataclasses import dataclass, replace

from app.parsers.base import UNLISTED_CHARGE
from app.services import fuliza

MPESA = "M-Pesa"
NCBA = "NCBA Bank"
MENTOR = "Mentor Sacco"
EQUITY = "Equity Bank"
# ab-341: people are keyed in one namespace whatever the statement, so the
# same phone number on M-Pesa and on a bank statement is the same person.
PERSON = "person"

_BUSINESS_TOKENS = {
    "LTD", "LIMITED", "PLC", "CO", "COMPANY", "ENTERPRISE", "ENTERPRISES", "SUPERMARKET", "SUPERMARKETS",
    "STORE", "STORES", "SHOP", "SHOPS", "MART", "HOTEL", "RESTAURANT", "CAFE", "PHARMACY", "CHEMIST",
    "HOSPITAL", "CLINIC", "MEDICAL", "SCHOOL", "ACADEMY", "UNIVERSITY", "COLLEGE", "SACCO", "BANK",
    "INSURANCE", "ASSURANCE", "AGENCIES", "AGENCY", "SERVICES", "SOLUTIONS", "KENYA", "INTERNATIONAL",
    "GROUP", "HOLDINGS", "MOTORS", "HARDWARE", "BUTCHERY", "SALON", "SPA", "BARBER", "BARBERSHOP",
    "BEAUTY", "PARLOR", "PARLOUR", "CHURCH", "PARISH", "ARCHDIOCESE", "DIOCESE", "MINISTRY", "COUNTY",
    "AUTHORITY", "WATER", "POWER", "PREPAID", "POSTPAID", "BUNDLES", "AIRTIME", "SAFARICOM", "AIRTEL",
    "TELKOM", "FUND", "CAPITAL", "INVESTMENTS", "TRADERS", "TRADING", "DISTRIBUTORS", "WHOLESALE",
    "PETROL", "STATION", "SERVICENTRE", "ENERGY", "OIL", "GAS", "TRAVEL", "TOURS", "SHUTTLE", "SACCO.",
    "FOODS", "BAKERY", "LOUNGE", "BAR", "PUB", "CINEMA", "STUDIOS", "TECHNOLOGIES", "SYSTEMS", "NETWORKS",
    "CHARGE", "CHARGES", "PURCHASE", "DUTY", "FEE", "FEES",
    # ab-336: business-type words, so names like GREENLEAF GROCERS can get an
    # AI suggestion. A word here only marks a business; it never picks a
    # category (that is the AI's job, from the whole name).
    "GROCER", "GROCERS", "GROCERIES", "GREENGROCERS", "WASH", "CARWASH", "CYBER", "WINES", "SPIRITS", "LIQUOR",
    "CATERERS", "CATERING", "PRINTERS", "PRINTING", "ELECTRONICS", "ELECTRICALS", "FURNITURE", "BOUTIQUE",
    "FASHION", "FASHIONS", "COLLECTIONS", "GARAGE", "AUTO", "SPARES", "TYRES", "PHOTOCOPY", "STATIONERS",
    "STATIONERY", "BOOKSHOP", "BOOKSTORE", "LAUNDRY", "DRYCLEANERS", "CLEANERS", "KITCHEN", "GRILL", "EATERY",
    "PIZZA", "CHICKEN", "BAKERS", "DAIRY", "FARM", "FARMS", "AGROVET", "AGROVETS", "VET", "VETERINARY", "DENTAL",
    "OPTICIANS", "LAB", "LABS", "LABORATORY", "GYM", "FITNESS", "STUDIO", "SALOON", "NAILS", "TAILORS",
    "CONSTRUCTION", "BUILDERS", "PLUMBING", "MOTOR", "LOGISTICS", "COURIER", "MOVERS", "TRANSPORTERS",
    # Not "BUS": banks use it for a business loan ("BUS REFINANCE").
    "TAXI", "CABS", "PARKING", "LODGE", "LODGING", "GUEST", "RESORT", "SUITES", "APARTMENTS", "MALL", "PLAZA",
    "CENTRE", "CENTER", "POINT", "DEPOT", "OUTLET", "WHOLESALERS", "SUPPLIES", "SUPPLIERS", "MERCHANTS",
}
_MONTHS = {
    "JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST", "SEPTEMBER", "OCTOBER",
    "NOVEMBER", "DECEMBER", "JAN", "FEB", "MAR", "APR", "JUN", "JUL", "AUG", "SEP", "SEPT", "OCT", "NOV", "DEC",
}

_FULIZA = re.compile(r"\b(?:FULIZA M-?PESA|WITH FULIZA)\b")


@dataclass(frozen=True)
class RowKey:
    kind: str | None
    value: str | None
    is_business: bool = False
    provider: str | None = None  # set for reference keys
    account_hash: str | None = None  # M-Pesa "Acc." reference, hashed
    number_kind: str | None = None  # 'paybill' | 'till' when a real number is on the row
    number: str | None = None
    name: str | None = None  # cleaned business/biller name when known
    match_text: str = ""  # cleaned text the shared-list patterns are matched against
    display: str = ""  # short label for rows with no readable name
    is_transfer_hint: bool = False
    name_learned: bool = False  # name borrowed from other users' M-Pesa rows (ab-253 PR 4)
    row_kind: str | None = None  # see the module docstring (ab-260)
    paid_with_overdraft: bool = False  # Fuliza covered (part of) this purchase - informational only
    # ab-269: a payment to/from a person (or an unnamed sender). The uploader
    # sees the statement text as the payee; nothing about it is shared.
    is_person: bool = False
    # ab-281: rows handled at import without asking the user.
    is_charge: bool = False  # a bank/mobile charge or excise duty on one
    is_loan_repayment: bool = False  # repaying a loan (gets the Loan Repayment category)
    # ab-341: who a person row is, for the uploader only: the name, and the
    # number as the statement prints it (masked or not). Neither is stored.
    person_name: str | None = None
    person_number: str | None = None
    # ab-341: the key this person had before ab-341, so choices remembered
    # under it still apply. New choices are saved under `value`.
    legacy_value: str | None = None
    legacy_provider: str | None = None


def normalize_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").upper()).strip()


# ab-333: some banks pack a row's details into one token joined by these
# ("MPS2ABCD~0712345~254700000000~NAME~2026-01-31"); split them first so
# the words survive.
_PACKED = re.compile(r"[~|]")


def strip_reference_codes(text: str) -> str:
    """Drops every token containing a digit (reference codes, phone and
    meter numbers, card masks, amounts) - what's left is the words."""
    return " ".join(t for t in _PACKED.sub(" ", text).split() if not re.search(r"\d", t))


def hash_value(provider: str, value: str, *, secret: str) -> str:
    digest = hmac.new(secret.encode(), f"{provider}|{value}".encode(), hashlib.sha256).hexdigest()
    return "h:" + digest[:32]


def looks_like_business(name: str) -> bool:
    words = re.findall(r"[A-Z]+", normalize_text(name))
    return any(w in _BUSINESS_TOKENS for w in words)


def _clean_name(name: str) -> str:
    name = normalize_text(name).rstrip(" .")
    return re.sub(r"\s+", " ", name).strip()


def _words_only(text: str) -> str:
    words = [w for w in strip_reference_codes(text).split() if w not in _MONTHS]
    return " ".join(words).strip(" .-")


def _number_row(kind: str, number: str, name: str, *, account: str | None, provider: str, secret: str) -> RowKey:
    name = _clean_name(name)
    account_hash = hash_value(provider, normalize_text(account), secret=secret) if account else None
    return RowKey(
        kind=kind,
        value=number,
        is_business=looks_like_business(name),
        account_hash=account_hash,
        number_kind=kind,
        number=number,
        name=name or None,
        match_text=name,
        display=f"{'Paybill' if kind == 'paybill' else 'Till'} {number}",
    )


# --- people (ab-341) ----------------------------------------------------------

# A Kenyan mobile number: 2547…/2541…, 07…/01…, +254 7… (a space allowed
# after the country code). Not part of a longer run of digits.
_FULL_PHONE = re.compile(r"(?<![\d*])(?:\+?254 ?|0)([17]\d{8})(?![\d*])")
# A masked one: visible prefix, a run of * / X / •, visible suffix.
_MASKED_PHONE = re.compile(r"(?<![\d*])(\+?254|0)([17]\d{0,5})([*X•]{2,})(\d{1,6})(?![\d*])")
# Words that sit around the number/name, not part of the name.
_PERSON_FILLER = {"TO", "FROM", "BY", "-"}


def phone_numbers(text: str | None) -> set[str]:
    """ab-347: the last 9 digits of every full Kenyan mobile number in the
    text (07…, 01…, 2547…, +254 7…). Masked numbers never count."""
    spaced = _PACKED.sub(" ", text or "")
    return {m.group(1) for m in _FULL_PHONE.finditer(spaced)}


def phone_tail(number: str | None) -> str | None:
    """ab-347: a saved number's last 9 digits when it's a Kenyan mobile
    number however it was typed (7…, 07…, 2547…, +254 7…), else None."""
    digits = re.sub(r"\D", "", number or "")
    if len(digits) < 9 or digits[-9] not in "17":
        return None
    if len(digits) > 9 and digits[:-9] not in ("0", "254"):
        return None
    return digits[-9:]


def _find_phone(text: str) -> tuple[str, str] | None:
    """(identity, the number as printed) for the first phone number in text."""
    if m := _FULL_PHONE.search(text):
        return "254" + m.group(1), m.group(0).strip()
    if m := _MASKED_PHONE.search(text):
        prefix = "254" + m.group(2)
        return f"{prefix}*{len(m.group(3))}*{m.group(4)}", m.group(0).strip()
    return None


def _phone_span(text: str) -> tuple[int, int] | None:
    m = _FULL_PHONE.search(text) or _MASKED_PHONE.search(text)
    return m.span() if m else None


def _person_name(text: str) -> str:
    """The name on a person row: the words after the number when there is
    one (M-Pesa "to 2547… - JANE DOE", packed "~2547…~VERONICA~…"),
    otherwise the row's words without the TO/FROM filler."""
    spaced = _PACKED.sub(" ", text)
    span = _phone_span(spaced)
    tail = spaced[span[1]:] if span else spaced
    words = [w for w in _words_only(tail).split() if w not in _PERSON_FILLER]
    return _clean_name(" ".join(words))


def _person(
    text: str, *, secret: str, name: str | None = None, legacy: tuple[str, str] | None = None,
    match_text: str = "",
) -> RowKey:
    """A person row keyed by who they are: full number, else masked number
    plus name, else name. `legacy` is (provider, identity) as keyed before
    ab-341."""
    spaced = _PACKED.sub(" ", text)
    name = _clean_name(name) if name is not None else _person_name(text)
    found = _find_phone(spaced)
    if found and _FULL_PHONE.search(spaced):
        identity = found[0]
    elif found:
        identity = f"{found[0]}|{name}"
    else:
        identity = f"name|{name or normalize_text(text)}"
    legacy_provider, legacy_identity = legacy or (None, None)
    return RowKey(
        kind="reference",
        value=hash_value(PERSON, identity, secret=secret),
        provider=PERSON,
        display="Transfer",
        match_text=match_text,
        is_person=True,
        person_name=name or None,
        person_number=found[1] if found else None,
        legacy_value=(
            hash_value(legacy_provider, normalize_text(legacy_identity), secret=secret) if legacy else None
        ),
        legacy_provider=legacy_provider,
    )


def person_display(name: str | None, number: str | None) -> str | None:
    """'JANE DOE · 254700000001' for the uploader, or None when the row has no
    name (the statement text is shown instead)."""
    if not name:
        return None
    return f"{name} · {number}" if number else name


def _person_row(provider: str, identity: str, *, secret: str, match_text: str = "") -> RowKey:
    # match_text stays empty for person transfers, so a person's name can
    # never hit a short shared-list pattern.
    return RowKey(
        kind="reference",
        value=hash_value(provider, normalize_text(identity), secret=secret),
        provider=provider,
        display="Transfer",
        match_text=match_text,
        is_person=True,
    )


def _name_row(
    name: str, *, match_text: str | None = None, is_charge: bool = False, is_loan_repayment: bool = False
) -> RowKey:
    name = _clean_name(name)
    if not name:
        return RowKey(kind=None, value=None)
    return RowKey(
        kind="name",
        value=name,
        is_business=looks_like_business(name),
        name=name,
        match_text=match_text or name,
        is_charge=is_charge,
        is_loan_repayment=is_loan_repayment,
    )


# --- M-Pesa ---------------------------------------------------------------

_MPESA_PAYBILL = re.compile(r"^PAY BILL(?: ONLINE)? TO (\d{4,8}) - (.+?)(?:\.? ACC\.? ?(.*))?$")
_MPESA_TILL = re.compile(r"^MERCHANT PAYMENT TO (\d{4,8}) - (.+)$")
_MPESA_B2C = re.compile(r"^BUSINESS PAYMENT FROM (\d{4,8}) - (.+?) VIA API\b")
_MPESA_BUNDLE = re.compile(r"^(?:RECHARGE FOR CUSTOMER|CUSTOMER BUNDLE PURCHASE)(?: WITH)? TO (\d{4,8}) ?([A-Z].*?)(?: BY - .*)?$")
_MPESA_PERSON = re.compile(r"^(?:CUSTOMER TRANSFER(?! OF FUNDS CHARGE)|CUSTOMER SEND MONEY|FUNDS RECEIVED FROM|SEND MONEY)\b.*?(?:TO|FROM)? ?(\d{9,12})? ?-? ?(.*)$")
_MPESA_NO_KEY = re.compile(r"^(?:AGENT |CUSTOMER WITHDRAWAL|WITHDRAW)")
_MPESA_ROW_KINDS = (
    (re.compile(fuliza.DRAW), "overdraft_draw"),
    (re.compile(fuliza.REPAYMENT), "overdraft_repayment"),
    (re.compile(r"^M-?SHWARI LOAN DISBURSE"), "loan_payout"),
    (re.compile(r"^M-?SHWARI LOAN REQUEST"), "loan_request"),
)


def _mpesa(text: str, secret: str) -> RowKey:
    cleaned = normalize_text(_FULIZA.sub("", text))
    for pattern, row_kind in _MPESA_ROW_KINDS:
        if pattern.match(cleaned):
            return RowKey(kind=None, value=None, row_kind=row_kind)
    if _MPESA_NO_KEY.match(cleaned):
        return RowKey(kind=None, value=None)
    if cleaned.startswith("M-SHWARI LOAN REPAYMENT"):
        return _name_row("M-SHWARI LOAN REPAYMENT", is_loan_repayment=True)
    if cleaned.startswith("AIRTIME PURCHASE"):
        return RowKey(kind="name", value="AIRTIME PURCHASE", is_business=True, name="AIRTIME PURCHASE", match_text="AIRTIME PURCHASE")
    if m := _MPESA_PAYBILL.match(cleaned):
        return _number_row("paybill", m.group(1), m.group(2), account=m.group(3), provider=MPESA, secret=secret)
    if m := _MPESA_TILL.match(cleaned):
        return _number_row("till", m.group(1), m.group(2), account=None, provider=MPESA, secret=secret)
    if m := _MPESA_B2C.match(cleaned):
        return _number_row("paybill", m.group(1), m.group(2), account=None, provider=MPESA, secret=secret)
    if m := _MPESA_BUNDLE.match(cleaned):
        return _number_row("paybill", m.group(1), m.group(2), account=None, provider=MPESA, secret=secret)
    if cleaned.endswith("CHARGE"):
        return _name_row(cleaned, is_charge=True)
    if m := _MPESA_PERSON.match(cleaned):
        old_identity = m.group(1) or m.group(2) or cleaned
        return _person(cleaned, secret=secret, legacy=(MPESA, old_identity))
    return _fallback(cleaned)


# --- NCBA -----------------------------------------------------------------

_NCBA_IB_OUT = re.compile(r"^IB OUTGOING MOBILE PAYMENTS (PAYBILL|BUYGOODS) \S+ (\d{4,12})$")
_NCBA_UTILITY = re.compile(r"^UTILITY PAYMENT (.+)$")
_NCBA_CARD = re.compile(r"^MERCHANT ATM TRANSACTION (.+)$")
_NCBA_PERSON_IN = re.compile(r"^MPESA PAYBILL TRANSFER MPESA REF: \S+ (.+)$")
_NCBA_NO_KEY = re.compile(r"^(?:INWARD CLEARING DIRECT DEBIT|IB OUTGOING MOBILE PAYMENTS (?!PAYBILL|BUYGOODS))")
_NCBA_LOAN = re.compile(r"^AA LOAN REPAYMENT\b ?(\d{6,})?")
_NCBA_CHARGES = re.compile(r"^(MOBILE PAYMENTS CHARGES|KE EXCISE DUTY|EXCISE DUTY|DEBIT CARD CHARGE|TRANSFER CHARGES|INWARD DIRECT DEBIT COMMISSION)\b")


def _ncba(text: str, secret: str) -> RowKey:
    if text.startswith("TRF TO M-PESA"):
        return RowKey(kind=None, value=None, is_transfer_hint=True)
    if m := _NCBA_IB_OUT.match(text):
        kind, number = m.groups()
        if kind == "BUYGOODS":
            return RowKey(kind="till", value=number, number_kind="till", number=number, display=f"Till {number}")
        # NCBA prints the account reference the payer typed, not the Paybill.
        return RowKey(
            kind="reference",
            value=hash_value(NCBA, number, secret=secret),
            provider=NCBA,
            display=f"Paybill payment · ref {number}",
        )
    if m := _NCBA_LOAN.match(text):
        account = m.group(1)
        if not account:
            return _name_row("AA LOAN REPAYMENT", is_loan_repayment=True)
        # One key per loan account, so a car loan and a personal loan keep
        # their own memory. Prefixed so it can't equal a PayBill reference
        # hash of the same digits.
        return RowKey(
            kind="reference",
            value=hash_value(NCBA, f"LOAN {account}", secret=secret),
            provider=NCBA,
            display=f"Loan repayment · acc {account}",
            match_text="AA LOAN REPAYMENT",
            is_loan_repayment=True,
        )
    if _NCBA_NO_KEY.match(text):
        return RowKey(kind=None, value=None)
    if m := _NCBA_CHARGES.match(text):
        return _name_row(m.group(1), is_charge=True)
    if m := _NCBA_UTILITY.match(text):
        return _name_row(_words_only(m.group(1)))
    if m := _NCBA_CARD.match(text):
        # Keep the prefix in match_text: some shared patterns include it
        # (e.g. 'MERCHANT ATM TRANSACTION * GOOGLE ONE').
        return _name_row(_words_only(m.group(1)), match_text=_words_only(text))
    if m := _NCBA_PERSON_IN.match(text):
        return _person(m.group(1), secret=secret, legacy=(NCBA, _words_only(m.group(1))))
    if text.startswith("IB INCOMING MOBILE PAYMENTS"):
        # Narrative may name an employer or a person: keep the key private.
        # Reading the shared list by text is still fine (nothing is shared
        # by a lookup), e.g. 'IB INCOMING MOBILE PAYMENTS * DLOCAL'.
        words = _words_only(text)
        return _person_row(NCBA, words, secret=secret, match_text=words)
    return _fallback(text)


# --- Mentor Sacco -----------------------------------------------------------

# Rows start with a document number token (ATRC-…, SJN-…, digits); the
# meaning is in the words after it. Shared-list patterns match a
# "SACCO LOAN …" match_text so generic words like "INSURANCE FEE" never hit
# other providers' rows.
_MENTOR_RECOVERY = re.compile(r"^LOAN RECOVERY:-\s*(.+)$")
_MENTOR_LOAN_LEDGER = re.compile(r"^(?:LOAN RECOVERY\((?:INT|PRN)\. PAID|INTEREST DUE\b|OFFSETING PRINCIPAL\b)")
_MENTOR_PAYOUT = re.compile(r"^[A-Z ]*LOAN\.\.\.")
_MENTOR_FEE = re.compile(r"^(LOAN APPRA?ISAL FEE|LOAN FORM|SMS CHARGES|INSURANCE FEE|GUARANTOR NOTIFICATION|EXCISE DUTY PAYABLE)\b")


def _mentor(text: str) -> RowKey:
    first, _, rest = text.partition(" ")
    words = rest if rest and re.search(r"\d", first) else text
    if _MENTOR_LOAN_LEDGER.match(words):
        return RowKey(kind=None, value=None, row_kind="loan_ledger")
    if _MENTOR_PAYOUT.match(words):
        return RowKey(kind=None, value=None, row_kind="loan_payout")
    if m := _MENTOR_RECOVERY.match(words):
        value = _clean_name(f"LOAN RECOVERY {_words_only(m.group(1))}")
        return _name_row(value, match_text=f"SACCO {value}", is_loan_repayment=True)
    if m := _MENTOR_FEE.match(words):
        fee = m.group(1)
        return _name_row(
            fee, match_text=f"SACCO LOAN FEE {fee}", is_charge=fee in ("SMS CHARGES", "EXCISE DUTY PAYABLE")
        )
    # Mentor glues reference codes on with a hyphen ("…Charges-SSPSP…");
    # split them off so the words survive strip_reference_codes.
    return _fallback(re.sub(r"(?<=[A-Z])-(?=[A-Z])", " ", text))


# --- Equity Bank ------------------------------------------------------------

# An M-Pesa transfer: "MPS <phone> <ref> <NAME> <refs…>", or the same without
# "MPS". Equity sometimes splits the phone's last digit onto the next token,
# so the person is identified by the name words, never the phone (ab-273).
_EQUITY_TRANSFER = re.compile(r"^(?:MPS\b|(?:254|07|01)\d{7,}\b)")
_EQUITY_CHARGES = re.compile(r"\b(?:CHARGES?|CHRGS|COMMISSION|EXCISE DUTY|LEDGER FEE)\b")


def _equity(text: str, secret: str) -> RowKey:
    if not _EQUITY_TRANSFER.match(text):
        key = _fallback(text)
        if key.kind == "name" and _EQUITY_CHARGES.search(text):
            key = replace(key, is_charge=True)
        return key
    words = _words_only(re.sub(r"^MPS\b", "", text))
    if words and looks_like_business(words):
        return _name_row(words)
    return _person_row(EQUITY, words or text, secret=secret)


# --- everything else ------------------------------------------------------

_UNLISTED_CHARGE = normalize_text(UNLISTED_CHARGE)


def _fallback(text: str, *, secret: str | None = None) -> RowKey:
    words = _words_only(text)
    # ab-341: a row with a phone number and no business words is a person
    # (Co-op "TRANSFER TO M-PESA 2547…", packed "MPS…~2547…~NAME~…").
    if secret and _find_phone(_PACKED.sub(" ", text)) and not looks_like_business(words):
        return _person(text, secret=secret)
    if not words:
        return RowKey(kind=None, value=None)
    # Private name key; only shared-list matches or business-looking
    # names count as business.
    return RowKey(kind="name", value=words, is_business=looks_like_business(words), name=words, match_text=words)


def extract_key(*, provider: str, description: str | None, direction: str, secret: str) -> RowKey:
    text = normalize_text(description)
    if not text:
        return RowKey(kind=None, value=None)
    if text == _UNLISTED_CHARGE:
        # ab-325: a fee the reader added for a statement that takes it off
        # the balance without a row of its own.
        return replace(_fallback(text), is_charge=True)
    if provider == MPESA:
        key = _mpesa(text, secret)
        # Same key either way: a purchase is categorised by what it
        # bought, however it was paid. The flag only lets the UI say so.
        if key.row_kind is None and _FULIZA.search(text):
            key = replace(key, paid_with_overdraft=True)
        return key
    if provider == NCBA:
        return _ncba(text, secret)
    if provider == MENTOR:
        return _mentor(text)
    if provider == EQUITY:
        return _equity(text, secret)
    return _fallback(text, secret=secret)
