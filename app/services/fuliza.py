"""M-Pesa debt movements have their own statement lines, separate from purchases.

Keep these expressions compatible with both Python and PostgreSQL so already
imported statements use the same descriptors as new import reviews.
"""
DRAW = r"^\s*OVERDRAFT\s+OF\s+CREDIT\s+PARTY(?:\s|$)"
REPAYMENT = r"^\s*OD\s+LOAN\s+REPAYMENT(?:\s|$)"
CHARGE = (
    r"^\s*(?:FULIZA(?:\s+M-?PESA)?|(?:OD|OVERDRAFT)(?:\s+LOAN)?)\s+"
    r"(?:(?:DAILY|ACCESS|MAINTENANCE|FACILITY)\s+)*(?:CHARGES?|FEES?|INTEREST)(?:\s|$)"
)
