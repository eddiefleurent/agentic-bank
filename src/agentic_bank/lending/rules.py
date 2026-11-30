"""Credit rules for the loan desk: pure functions over Decimal, no I/O, no model.

The model never sees a threshold and never picks a number. Bands, APR, payment and the DTI cutoff
all live here, so every figure in an offer can be reproduced (and tested) without the agent.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

MIN_CENTS = 100_000
MAX_CENTS = 2_500_000
LONG_TERM_MIN_CENTS = 500_000  # the 60-month term needs at least $5,000
TERMS = (24, 36, 48, 60)
CENT = Decimal("0.01")
OFFER_DAYS = 30


class Purpose(StrEnum):
    debt_consolidation = "debt_consolidation"
    home_improvement = "home_improvement"
    major_purchase = "major_purchase"
    medical = "medical"
    other = "other"
    business = "business"
    education = "education"
    gambling = "gambling"


REJECTED_PURPOSES = frozenset({Purpose.business, Purpose.education, Purpose.gambling})
PURPOSE_APR_ADJUST = {Purpose.debt_consolidation: Decimal("-0.50"), Purpose.other: Decimal("1.00")}
TERM_APR_ADJUST = {24: Decimal("0"), 36: Decimal("0"), 48: Decimal("0.75"), 60: Decimal("1.50")}
BAND_APR = {"A": Decimal("8.99"), "B": Decimal("12.99"), "C": Decimal("18.99")}
BAND_DTI_CUTOFF = {"A": Decimal("40"), "B": Decimal("40"), "C": Decimal("36")}


@dataclass(frozen=True)
class Option:
    term_months: int
    apr: Decimal
    monthly: Decimal
    total_interest: Decimal
    dti_after: Decimal

    def choice(self) -> dict[str, str | int]:
        """What the customer's agent is shown while picking a term."""
        return {"term_months": self.term_months, "apr": str(self.apr), "monthly": str(self.monthly)}


@dataclass(frozen=True)
class Pricing:
    band: str | None
    options: tuple[Option, ...]
    reason: str | None  # "score" or "dti" when there is nothing to offer


def money(cents: int) -> str:
    return str((Decimal(cents) / 100).quantize(CENT, ROUND_HALF_UP))


def check_request(amount_cents: int, purpose: Purpose) -> str | None:
    """Why the task is rejected outright, or None."""
    if not MIN_CENTS <= amount_cents <= MAX_CENTS:
        return "amount outside $1,000 to $25,000"
    if purpose in REJECTED_PURPOSES:
        return f"purpose {purpose.value} is not offered"
    return None


def band_for(score: int) -> str | None:
    if score < 620:
        return None
    return "C" if score < 680 else "B" if score < 740 else "A"


def monthly_payment(principal: Decimal, apr: Decimal, months: int) -> Decimal:
    """Standard amortization, rounded half up to cents."""
    rate = apr / 100 / 12
    payment = principal * rate / (1 - (1 + rate) ** -months)
    return payment.quantize(CENT, ROUND_HALF_UP)


def price(
    amount_cents: int, purpose: Purpose, score: int, income_cents: int, monthly_debt_cents: int
) -> Pricing:
    band = band_for(score)
    if band is None:
        return Pricing(None, (), "score")
    principal = Decimal(amount_cents) / 100
    income = Decimal(income_cents) / 100
    debt = Decimal(monthly_debt_cents) / 100
    options = []
    for term in TERMS:
        if term == 60 and (band == "C" or amount_cents < LONG_TERM_MIN_CENTS):
            continue
        apr = BAND_APR[band] + PURPOSE_APR_ADJUST.get(purpose, Decimal(0)) + TERM_APR_ADJUST[term]
        monthly = monthly_payment(principal, apr, term)
        dti = (debt + monthly) / income * 100
        if dti <= BAND_DTI_CUTOFF[band]:  # the raw ratio decides; rounding is for display only
            interest = monthly * term - principal
            options.append(
                Option(term, apr, monthly, interest, dti.quantize(Decimal("0.1"), ROUND_HALF_UP))
            )
    return Pricing(band, tuple(options), None if options else "dti")


def make_offer(
    option: Option, amount_cents: int, offer_id: str, now: datetime
) -> dict[str, str | int | bool]:
    return {
        "decision": "prequalified",
        "offer_id": offer_id,
        "amount": money(amount_cents),
        "term_months": option.term_months,
        "apr": str(option.apr),
        "monthly": str(option.monthly),
        "total_interest": str(option.total_interest),
        "dti_after": str(option.dti_after),
        "soft_pull": True,
        "expires_at": (now + timedelta(days=OFFER_DAYS)).isoformat(timespec="seconds"),
    }
