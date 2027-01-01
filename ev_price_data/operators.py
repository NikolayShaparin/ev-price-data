"""Prices only from a list of operators, for sources in which tariffs have no mark for paying without a contract.

Each such source has a table of the operators whose amounts were compared with their published prices.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal

from . import ocpi
from .model import ComponentKind, Current, PriceComponent, RawTariff, Tax
from .vat import including_vat

_TIME_KINDS = (ComponentKind.CHARGING, ComponentKind.IDLE)
_HALF_CENT = Decimal("0.005")


@dataclass(frozen=True)
class Operator:
    """An operator whose tariffs are used. Its amounts are read as without VAT."""

    checked: date
    """When the data was compared with the prices that the operator publishes."""
    evidence: str
    lowest: Mapping[Current, Mapping[int, Decimal]]
    """The lowest published price per kWh in euros including VAT, by current and by the power in kW from
    which it applies. A point whose current or power has no entry gets no price."""
    amounts: frozenset[Decimal] | None = None
    """If set, the only prices per kWh including VAT, in whole cents, that are published."""
    delayed_time_vat: Decimal | None = None
    """The VAT rate of prices for time that start after some time of the session, if it is not that of the country."""
    has_blocking_fee: bool = False
    """The operator names a blocking fee for all its points, so the price of a tariff without one is unknown."""


def tariffs_of_listed_operator(
    operators: Mapping[str, Operator],
    connectors: Sequence[Sequence[ocpi.DatedTariff | None]],
    *,
    country: str,
    party: str,
    power_kw: float | None,
    current: Current | None,
    problems: Counter[str],
) -> tuple[tuple[RawTariff, ...], datetime | None]:
    """The tariffs of a point for `ChargingPoint`, and when the newest of those that can give its price was changed.

    `party` is that of the location, and `operators` has the same form of key, such as `IE*ESB`.
    `connectors` has for each connector one entry per tariff that it names, None for one that cannot be
    found or whose ID is not unique.

    The price is unknown unless all tariffs belong to `party`, their amounts can be without VAT, and
    every price per kWh, with VAT and rounded to cents, is one that the operator publishes or more.
    """
    named = [tariff for connector in connectors for tariff in connector]
    if not named:
        return (), None
    operator = operators.get(party)
    if operator is None:
        problems["tariff: operator not on the list"] += 1
        return (), None
    by_connector: list[dict[RawTariff, ocpi.DatedTariff]] = []
    for connector in connectors:
        found: dict[RawTariff, ocpi.DatedTariff] = {}
        for tariff in connector:
            if tariff is None:
                return _unknown("tariff: ID not in the file or not unique", problems)
            if tariff.party != party:
                return _unknown("tariff: of another party", problems)
            if tariff.tariff.tax is Tax.GROSS:
                return _unknown("tariff: states VAT included, unlike the operator's others", problems)
            read = _as_net(tariff.tariff, operator, country)
            if not _is_published_price(read, operator, country, power_kw, current):
                return _unknown("tariff: not a published price of the operator", problems)
            if operator.has_blocking_fee and not _has_time_price(read):
                return _unknown("tariff: without the blocking fee of the operator", problems)
            found[read] = tariff
        by_connector.append(found)
    common = ocpi.common_to_connectors(by_connector)
    if common is None:
        return _unknown("tariff: differs between the connectors of a point", problems)
    return tuple(common), ocpi.newest_change(common.values())


def _unknown(problem: str, problems: Counter[str]) -> tuple[tuple[RawTariff, ...], None]:
    problems[problem] += 1
    return (ocpi.UNKNOWN_TARIFF,), None


def _as_net(tariff: RawTariff, operator: Operator, country: str) -> RawTariff:
    """Prices with a VAT rate of their own already include it, as the price rules know only that of the country."""
    rate = operator.delayed_time_vat
    components = tuple(
        replace(c, price=_with_own_vat(c, country, rate), tax=Tax.GROSS, vat_percent=None)
        if rate is not None and c.kind in _TIME_KINDS and c.conditions.from_minute > 0
        else c
        for c in tariff.components
    )
    return replace(tariff, components=components, tax=Tax.NET)


def _has_time_price(tariff: RawTariff) -> bool:
    return any(c.kind in _TIME_KINDS and c.price != 0 for c in tariff.components)


def _with_own_vat(component: PriceComponent, country: str, rate: Decimal) -> Decimal | None:
    if component.price is None:
        return None
    return including_vat(component.price, Tax.NET, component.vat_percent, country, Tax.UNSTATED, rate)


def _is_published_price(
    tariff: RawTariff, operator: Operator, country: str, power_kw: float | None, current: Current | None
) -> bool:
    """Whether every price per kWh is one that the operator publishes, or more where it names no list."""
    by_power = operator.lowest.get(current, {}) if current is not None else {}
    reached = [kw for kw in by_power if kw == 0 or (power_kw is not None and power_kw >= kw)]
    if not reached:
        return False
    lowest = by_power[max(reached)]
    for component in tariff.components:
        if component.kind is not ComponentKind.ENERGY:
            continue
        if component.price is None:
            return False
        price = including_vat(component.price, tariff.tax, component.vat_percent, country, Tax.UNSTATED)
        # Compared as rounded to whole cents, half a cent up.
        if price is None or price < lowest - _HALF_CENT:
            return False
        if operator.amounts is not None and not any(-_HALF_CENT <= price - a < _HALF_CENT for a in operator.amounts):
            return False
    return True
