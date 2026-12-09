"""Product areas that can be priced separately in an admin plan."""

from typing import TypedDict


class PricingFeature(TypedDict):
    key: str
    label: str


# Keep this catalog aligned with the customer-facing modules in Sidebar.tsx.
# Stable keys are persisted in plan_prices; labels may be adjusted without
# changing a plan's identity.
PRICING_FEATURES: tuple[PricingFeature, ...] = (
    {"key": "accounts", "label": "Accounts"},
    {"key": "transactions", "label": "Transactions"},
    {"key": "uploads", "label": "Statement uploads"},
    {"key": "planner", "label": "Planner"},
    {"key": "loans", "label": "Loans"},
    {"key": "reports", "label": "Reports"},
    {"key": "notifications", "label": "Notifications"},
)

PRICING_FEATURE_BY_KEY = {feature["key"]: feature for feature in PRICING_FEATURES}
