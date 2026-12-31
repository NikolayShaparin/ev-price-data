"""Lithuania: the national access point for charging points, operated by AB Via Lietuva."""

from datetime import date
from decimal import Decimal

from ..model import Current
from ..operators import Operator

_CHECKED = date(2026, 12, 31)

OPERATORS: dict[str, Operator] = {
    "LT*ELD": Operator(
        _CHECKED,
        "With 21% added, equal to its prices including VAT (https://www.eldrive.eu/lt-lt/pricing).",
        {Current.AC: {0: Decimal("0.35")}, Current.DC: {0: Decimal("0.45")}},
    ),
    "LT*008": Operator(
        _CHECKED,
        "Eleport. With 21% added, equal to its prices (https://eleport.com/lt/ikrovimas/), except for 0.48 EUR at"
        " two sites where the page says 0.49.",
        {Current.AC: {0: Decimal("0.39")}, Current.DC: {0: Decimal("0.41")}},
        amounts=frozenset(map(Decimal, ("0.39", "0.41", "0.45", "0.46", "0.49"))),
    ),
    "LT*LLT": Operator(
        _CHECKED,
        "Lidl. With 21% added, AC equals its price and DC is 1 ct above it"
        " (https://www.lidl.lt/c/e-mobilumas/s10024740).",
        {Current.AC: {0: Decimal("0.36")}, Current.DC: {0: Decimal("0.43")}},
    ),
    "LT*IGN": Operator(
        _CHECKED,
        "Ignitis. With 21% added, equal to its range of prices and its blocking fee (https://ignitison.lt/kainos)."
        " Its lowest price for AC is not known yet.",
        {Current.DC: {45: Decimal("0.32"), 150: Decimal("0.39")}},
    ),
}
"""Operators whose tariffs are used, by party."""
