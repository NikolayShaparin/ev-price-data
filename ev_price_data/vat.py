"""VAT rates, and how to read prices that state neither gross nor net.

Areas with VAT rules of their own inside a country are not recognised. Their net prices are converted
with the rate of the country, which can be wrong there; gross prices are not affected:

- Jungholz and Mittelberg (Austria) use the German rate.
- Büsingen (Germany) is outside the EU's VAT area and uses the Swiss rate.
- Heligoland (Germany) has no VAT.
"""

from decimal import Decimal
from typing import NamedTuple

from .model import Tax


class Reading(NamedTuple):
    tax: Tax
    reason: str


type SourceOrOperator = tuple[str, str | None] | tuple[str, str | None, str]

UNLABELLED_PRICES: dict[SourceOrOperator, Reading] = {
    ("ndw", None, "NL*QWC"): Reading(
        Tax.NET,
        "A rate of 0% is stated. With 21% added, 4,698 of 4,715 stations equal the operator's own price list"
        " (https://qwello.nl/tarieven).",
    ),
    ("ndw", None, "NL*EFL"): Reading(
        Tax.NET,
        "No rate is stated. The operator documents its tariffs as excluding VAT"
        " (https://help.e-flux.io/en/articles/16453076-payment-fees-explained-scan2pay-tap2pay-and-roaming-cards).",
    ),
    ("ndw", None, "NL*SGM"): Reading(
        Tax.NET,
        "Some tariffs state no rate. With 21% added, their fees equal those reported for two sites by ANWB.",
    ),
    ("qualicharge", None, "FR*DRV"): Reading(
        Tax.NET,
        "With 20% added, the amounts equal the operator's prices for paying without its app"
        " (https://driveco.com/conducteurs/).",
    ),
    ("qualicharge", None, "FR*ZUN"): Reading(
        Tax.NET,
        "With 20% added, the amount for fast charging equals the operator's price as reported by a comparison"
        " (https://lesvoitures.fr/prix-recharge-voiture-electrique/).",
    ),
    ("ocpdb", "datex2_chargecloud"): Reading(
        Tax.GROSS,
        "No tax label is stated. Energy prices and blocking fees equal the published ad-hoc prices of N-ERGIE,"
        " Berliner Stadtwerke, deer, Mainova, BS|ENERGY, Stadtwerke Heidelberg and infra fürth"
        " (gross amounts, checked 2026-12-25).",
    ),
    ("charging_export_de", "mob-enbwag"): Reading(
        Tax.GROSS,
        "No tax label is stated in the NDJSON export. All 12,137 points matched with datex2_enbw in OCPDB equal its"
        " net price plus 19% (compared 2026-12-26).",
    ),
    ("charging_export_de", "mob-echs"): Reading(
        Tax.GROSS,
        "No tax label is stated in the NDJSON export. Its prices equal those that datex2_e_clearing_net in OCPDB labels"
        " as net, plus 19%, at all 1,291 points with one tariff there, and one of the two tariffs at the others that"
        " both have (compared 2026-12-30).",
    ),
    ("charging_export", "ecomovement"): Reading(
        Tax.GROSS,
        "No tax label is stated in the NDJSON export. The exporter (github.com/jeroentrappers/charging) documents"
        " that every price of this feed is net with a tax rate and that it adds the tax (docs/sources.md, grossPrice"
        " in internal/datex/afir_json.go). The data agrees: most operators' prices are a round net amount * 1.21,"
        " and Fastned 0.77, Electra 0.79 and Shell 0.56/0.79 are round gross prices (checked 2026-12-25). A price"
        " that the feed did not label would be passed on unchanged. Monta stays unstated because the exporter does"
        " not mark which of its prices include VAT, and Colruyt Group (0.33 * 1.21 = 0.40) matches the DATS 24"
        " card price rather than the 0.53 bank-card price.",
    ),
}
"""How to read prices without a label, by source and sub-source, and optionally operator.

The IDs must be exactly those of the source, for example `datex2_chargecloud`; the sub-source is None
only for sources without sub-sources. The operator is its code (`DE*ABC`) or its name. An entry with
operator goes before the one of the sub-source, and one with the code before one with the name.
Without an entry the prices are unknown, as with `UNSTATED`.
Operators of the Netherlands whose prices stay unknown on purpose are listed with the reason in
`sources.netherlands.VAT_READINGS`."""

EXCLUDED_SUB_SOURCES: dict[tuple[str, str], str] = {}
"""Sub-sources of which all prices are unknown, whether they have a label or not, with the reason."""

STANDARD_RATES: dict[str, Decimal] = {
    "AT": Decimal(20),
    "BE": Decimal(21),
    "CH": Decimal("8.1"),
    "DE": Decimal(19),
    "FI": Decimal("25.5"),
    "FR": Decimal(20),
    # A reduced rate for electricity that ends on 2030-12-31. The table has no end dates, so change it then.
    "IE": Decimal(9),
    "IT": Decimal(22),
    "LI": Decimal("8.1"),
    "LT": Decimal(21),
    "NL": Decimal(21),
}
"""Percent by country. Territories with a country code and rate of their own, such as Réunion (RE),
are not covered by the entry of the country they belong to."""

_TOLERANCE = Decimal("0.000001")


def is_excluded(source: str, sub_source: str | None) -> bool:
    return sub_source is not None and (source, sub_source) in EXCLUDED_SUB_SOURCES


def reading_of_unlabelled(source: str, sub_source: str | None, party: str | None, operator: str | None) -> Tax:
    keys: list[SourceOrOperator] = [(source, sub_source, name) for name in (party, operator) if name]
    for key in [*keys, (source, sub_source)]:
        if key in UNLABELLED_PRICES:
            return UNLABELLED_PRICES[key].tax
    return Tax.UNSTATED


def including_vat(
    price: Decimal,
    tax: Tax,
    stated_percent: Decimal | None,
    country: str,
    unlabelled: Tax,
    own_percent: Decimal | None = None,
) -> Decimal | None:
    """None if the price including VAT cannot be determined.

    `unlabelled` says how to read prices without a label. A stated rate of 0 is usually an empty
    field, so a net price with it counts as one without a label. `own_percent` replaces the standard
    rate of the country for a price that is known to be taxed differently.
    """
    if tax is Tax.NET and stated_percent == 0:
        tax = Tax.UNSTATED
    if tax is Tax.UNSTATED:
        tax = unlabelled
        stated_percent = stated_percent or None
    if price == 0 or tax is Tax.GROSS:
        return price
    standard = STANDARD_RATES.get(country) if own_percent is None else own_percent
    if tax is Tax.UNSTATED or standard is None:
        return None
    if stated_percent is not None and not _is_same_rate(stated_percent, standard):
        return None
    return price * (1 + standard / 100)


def _is_same_rate(stated: Decimal, standard: Decimal) -> bool:
    """Whether the stated rate is the standard rate, as a percentage or as a fraction such as 0.19."""
    if not stated.is_finite() or not 0 < stated <= 100:
        return False
    return any(abs(percent - standard) < _TOLERANCE for percent in (stated, stated * 100))
