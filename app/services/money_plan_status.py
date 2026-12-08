from typing import Literal

PlanStatus = Literal["draft", "active", "closed", "archived"]

# A midnight end is exclusive. A historical end during a day includes that day.
NAIROBI_TODAY = "(now() AT TIME ZONE 'Africa/Nairobi')::date"


def plan_start_day(alias: str = "") -> str:
    return f"({alias}starts_at AT TIME ZONE 'Africa/Nairobi')::date"


def plan_end_day(alias: str = "") -> str:
    return f"(({alias}ends_at - interval '1 microsecond') AT TIME ZONE 'Africa/Nairobi')::date"


def plan_status(alias: str = "") -> str:
    return f"""(CASE
        WHEN {alias}status = 'archived' THEN 'archived'
        WHEN {NAIROBI_TODAY} > {plan_end_day(alias)} THEN 'closed'
        WHEN {NAIROBI_TODAY} < {plan_start_day(alias)} AND {alias}started_at IS NULL THEN 'draft'
        ELSE 'active'
    END)"""


def plan_status_since(alias: str = "") -> str:
    return f"""CASE {plan_status(alias)}
        WHEN 'archived' THEN {alias}updated_at
        WHEN 'closed' THEN ({plan_end_day(alias)} + 1)::timestamp AT TIME ZONE 'Africa/Nairobi'
        WHEN 'draft' THEN {alias}created_at
        ELSE LEAST({alias}started_at, {plan_start_day(alias)}::timestamp AT TIME ZONE 'Africa/Nairobi')
    END"""
