"""Ireland: the national access point for charging points, operated by Transport Infrastructure Ireland (TII)."""

from datetime import date
from decimal import Decimal

from ..model import Current
from ..operators import Operator

_CHECKED = date(2026, 12, 31)

OPERATORS: dict[str, Operator] = {
    "IE*ESB": Operator(
        _CHECKED,
        "With 9% added, equal to its rates for contactless payment"
        " (https://esb.ie/what-we-do/ecars/price-plans).",
        {Current.AC: {0: Decimal("0.72")}, Current.DC: {0: Decimal("0.85")}},
    ),
    "IE*LDL": Operator(
        _CHECKED,
        "With 9% added, equal to its published prices"
        " (https://www.lidl.ie/c/electric-vehicle-charging-points/s10020571).",
        {Current.AC: {0: Decimal("0.61")}, Current.DC: {0: Decimal("0.63")}},
    ),
    "IE*IOY": Operator(
        _CHECKED,
        "With 9% added, equal to the price for paying directly at one site, and 0.85 EUR at six others; the page"
        " says that a station can cost more (https://www.ionity.eu/ie). The blocking fee is taxed at 23%.",
        {Current.DC: {0: Decimal("0.81")}},
        delayed_time_vat=Decimal(23),
    ),
    "IE*CKE": Operator(
        _CHECKED,
        'Its page names no price. With 9% added, the data equals the "up to 69c per kWh" of a newspaper'
        " (https://www.irishtimes.com/motors/2026/09/02/"
        "ev-public-charging-price-rises-can-i-save-money-by-shopping-around/).",
        {Current.DC: {0: Decimal("0.69")}},
    ),
}
"""Operators whose tariffs are used, by party."""
