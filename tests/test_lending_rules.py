"""The loan desk's credit rules: every figure an offer shows is reproduced here, without a model."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from agentic_bank.lending.bureau import LocalBureau
from agentic_bank.lending.rules import (
    Purpose,
    band_for,
    check_request,
    make_offer,
    money,
    price,
)

DEBT = Purpose.debt_consolidation


def quote(user: str, amount: int = 800_000, purpose: Purpose = DEBT):
    file = LocalBureau().soft_pull(user)
    assert file is not None
    return price(amount, purpose, file.score, file.income_cents, file.monthly_debt_cents)


def test_alex_gets_four_terms() -> None:
    pricing = quote("alex")
    assert pricing.band == "A"
    got = [(o.term_months, str(o.apr), str(o.monthly)) for o in pricing.options]
    assert got == [
        (24, "8.49", "363.61"),
        (36, "8.49", "252.50"),
        (48, "9.24", "199.99"),
        (60, "9.99", "169.94"),
    ]
    thirty_six = pricing.options[1]
    assert str(thirty_six.total_interest) == "1090.00"
    assert str(thirty_six.dti_after) == "18.0"


def test_sam_is_declined_for_dti() -> None:
    pricing = quote("sam")
    assert (pricing.band, pricing.options, pricing.reason) == ("C", (), "dti")


def test_jordan_is_declined_for_score() -> None:
    pricing = quote("jordan")
    assert (pricing.band, pricing.options, pricing.reason) == (None, (), "score")


@pytest.mark.parametrize(
    ("score", "band"),
    [(619, None), (620, "C"), (679, "C"), (680, "B"), (739, "B"), (740, "A")],
)
def test_band_edges(score: int, band: str | None) -> None:
    assert band_for(score) == band


def test_purpose_adjustments() -> None:
    other = quote("alex", purpose=Purpose.other).options[0]
    medical = quote("alex", purpose=Purpose.medical).options[0]
    assert (str(other.apr), str(medical.apr)) == ("9.99", "8.99")


def test_sixty_months_needs_band_a_or_b_and_five_thousand() -> None:
    small = quote("alex", amount=499_900)
    assert [o.term_months for o in small.options] == [24, 36, 48]
    assert 60 in [o.term_months for o in quote("alex", amount=500_000).options]
    band_c = price(800_000, DEBT, 650, 2_000_000, 0)  # plenty of income: only the band blocks it
    assert band_c.band == "C"
    assert [o.term_months for o in band_c.options] == [24, 36, 48]


def test_band_c_uses_the_lower_dti_cutoff() -> None:
    # DTI lands between 36% and 40% for every term: band B passes, band C is cut off.
    c = price(800_000, DEBT, 650, 1_000_000, 350_900)
    b = price(800_000, DEBT, 700, 1_000_000, 350_900)
    assert c.reason == "dti"
    assert [o.term_months for o in b.options]


@pytest.mark.parametrize("amount", [99_999, 2_500_001])
def test_amount_range_is_rejected(amount: int) -> None:
    assert check_request(amount, DEBT) is not None


@pytest.mark.parametrize("amount", [100_000, 2_500_000])
def test_amount_range_edges_pass(amount: int) -> None:
    assert check_request(amount, DEBT) is None


@pytest.mark.parametrize("purpose", [Purpose.business, Purpose.education, Purpose.gambling])
def test_rejected_purposes(purpose: Purpose) -> None:
    assert check_request(800_000, purpose) is not None


def test_offer_shape() -> None:
    option = quote("alex").options[1]
    offer = make_offer(option, 800_000, "pq_alex_x", datetime(2026, 1, 1, tzinfo=UTC))
    assert offer["amount"] == "8000.00"
    assert offer["monthly"] == "252.50"
    assert offer["soft_pull"] is True
    assert offer["expires_at"] == "2026-01-31T00:00:00+00:00"


def test_money_rounds_half_up() -> None:
    assert money(800_000) == "8000.00"
    assert Decimal(money(1)) == Decimal("0.01")


def test_dti_cutoff_uses_the_raw_ratio() -> None:
    # 36 months: (3751.50 + 252.50) / 10000 is 40.04%, which would display as 40.0 and slip in.
    pricing = price(800_000, DEBT, 752, 1_000_000, 375_150)
    assert [o.term_months for o in pricing.options] == [48, 60]
