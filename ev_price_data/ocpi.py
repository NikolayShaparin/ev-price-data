"""Reading of tariffs that follow OCPI, as far as the sources do it in the same way.

Where sources differ, the difference is a parameter or stays in the adapter.
"""

import math
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, tzinfo
from decimal import Decimal, InvalidOperation
from typing import Any

from .model import (
    EVERY_DAY,
    MINUTES_PER_DAY,
    ChargingPoint,
    ComponentKind,
    Conditions,
    Current,
    PriceComponent,
    RawTariff,
    TariffUse,
    Tax,
)

KINDS = {
    "ENERGY": ComponentKind.ENERGY,
    "FLAT": ComponentKind.START,
    "TIME": ComponentKind.CHARGING,
    "PARKING_TIME": ComponentKind.IDLE,
}
UNKNOWN_TARIFF = RawTariff("", (PriceComponent(ComponentKind.ENERGY, None),), use=TariffUse.AD_HOC)
"""Makes the price of a point unknown, whatever other tariffs it has."""

_PLAUSIBLE_KW = (1, 2000)
# Rounding the energy up to the next kWh costs less than one kWh more and is ignored.
_MAX_ENERGY_STEP_WH = 1000
_PER_HOUR = (ComponentKind.CHARGING, ComponentKind.IDLE)
_USES = {"AD_HOC_PAYMENT": TariffUse.AD_HOC, "REGULAR": TariffUse.REGULAR}
_WEEKDAYS = {
    name: day for day, name in enumerate(("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"))
}


@dataclass(frozen=True)
class DatedTariff:
    tariff: RawTariff
    updated: datetime | None
    party: str
    """Country and party code of the owner of the tariff, for example `FI*ABC`."""


def number(value: Any) -> Decimal | None:
    """None if the value is no finite number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def text(value: Any) -> str | None:
    """None for a value that is no text or only spaces."""
    return value.strip() or None if isinstance(value, str) else None


def evses_of(location: Any, problems: Counter[str]) -> list[Any]:
    """The `evses` of the object that states them, none if it cannot be read."""
    evses = (location.get("evses") or []) if isinstance(location, dict) else None
    if isinstance(evses, list):
        return evses
    problems["location: unreadable"] += 1
    return []


def connectors_of(evse: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [c for c in evse.get("connectors") or [] if isinstance(c, dict)]


def is_within(
    latitude: float, longitude: float, latitudes: tuple[float, float], longitudes: tuple[float, float]
) -> bool:
    return latitudes[0] <= latitude <= latitudes[1] and longitudes[0] <= longitude <= longitudes[1]


def power_kw(watts: Any) -> float | None:
    """A stated power in watts as kW. None if it is unreadable or implausible."""
    stated = number(watts)
    if stated is None or not _PLAUSIBLE_KW[0] <= stated / 1000 <= _PLAUSIBLE_KW[1]:
        return None
    return float(stated) / 1000


def current(power_type: Any) -> Current | None:
    text = str(power_type)
    return Current.DC if text == "DC" else Current.AC if text.startswith("AC_") else None


def strongest(connectors: Iterable[tuple[float | None, Current | None]]) -> tuple[float | None, Current | None]:
    """Power and current of the strongest connector, because only one connector of a point can be used at a time."""
    return max(connectors, key=lambda connector: connector[0] or 0, default=(None, None))


def newest_per_evse_id(
    entries: Iterable[tuple[ChargingPoint, datetime | None]], problems: Counter[str]
) -> list[ChargingPoint]:
    """The points in their order; of those with the same EVSE ID only the one changed last.

    Each point comes with the time of its last change. One without it counts as the oldest.
    """
    points: list[ChargingPoint] = []
    newest: dict[str, tuple[datetime, int]] = {}
    for point, updated in entries:
        if point.matching_id is not None:
            updated = updated or datetime.min.replace(tzinfo=UTC)
            previous = newest.get(point.matching_id)
            if previous is not None:
                problems["point: EVSE ID occurs twice"] += 1
            if previous is None or updated > previous[0]:
                newest[point.matching_id] = updated, len(points)
        points.append(point)
    return [p for i, p in enumerate(points) if p.matching_id is None or newest[p.matching_id][1] == i]


def common_to_connectors(
    by_connector: Sequence[Mapping[RawTariff, DatedTariff]],
) -> Mapping[RawTariff, DatedTariff] | None:
    """The tariffs of a point. None if its connectors differ in them.

    The price of one connector would be shown for the others as well.
    """
    if not by_connector:
        return {}
    first = by_connector[0]
    return None if any(found.keys() != first.keys() for found in by_connector) else first


def newest_change(tariffs: Iterable[DatedTariff]) -> datetime | None:
    """When the newest of the tariffs that can give the price was changed."""
    times = [t.updated for t in tariffs if t.updated and t.tariff.use in (TariffUse.AD_HOC, TariffUse.UNSTATED)]
    return max(times, default=None)


def moment(text: Any, *, naive_is_utc: bool) -> datetime | None:
    """None if unreadable. OCPI means UTC by a time without time zone; without `naive_is_utc` it is unreadable."""
    try:
        result = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if result.tzinfo is not None:
        return result
    return result.replace(tzinfo=UTC) if naive_is_utc else None


def local_moment(text: Any, zone: tzinfo) -> datetime | None:
    """For a source that means its local time by a time without time zone. In UTC, None if unreadable.

    A time that occurs twice when the clocks are turned back counts as the first one.
    """
    try:
        result = datetime.fromisoformat(text)
        return (result if result.tzinfo else result.replace(tzinfo=zone)).astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def is_placeholder(moment: date) -> bool:
    """Whether a source states it in place of a time that it does not know, as NDW does with 0001-01-01."""
    return moment.year == 1


def changed(text: Any, *, naive_is_utc: bool) -> datetime | None:
    """Like `moment`, for the time of a change: a placeholder is None as well."""
    result = moment(text, naive_is_utc=naive_is_utc)
    return None if result is None or is_placeholder(result) else result


def tariff_use(tariff_type: str | None) -> TariffUse:
    if not tariff_type:
        return TariffUse.UNSTATED
    return _USES.get(tariff_type, TariffUse.OTHER)


def restrictions_of(element: Mapping[str, Any]) -> dict[str, Any]:
    """The restrictions of an element that have a value."""
    return {name: value for name, value in (element.get("restrictions") or {}).items() if value is not None}


def is_reservation(restrictions: Mapping[str, Any]) -> bool:
    """Whether an element is the price of a reservation, not of charging."""
    return "reservation" in restrictions


def without_reservations(elements: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [e for e in elements if not is_reservation(restrictions_of(e))]


def price_components(elements: Iterable[Mapping[str, Any]]) -> list[PriceComponent]:
    """The components of all elements, in their order. Those of an unknown kind are left to `unsupported_terms`."""
    return [
        component(KINDS[price["type"]], price, applies, read_step=step_if_readable)
        for element in elements
        for applies in (conditions(restrictions_of(element)),)
        for price in element["price_components"]
        if price["type"] in KINDS
    ]


def unsupported_terms(elements: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """For `RawTariff.unsupported`: unknown kinds of prices, and energy billed in large steps."""
    terms: set[str] = set()
    for element in elements:
        for price in element["price_components"]:
            if price["type"] not in KINDS:
                terms.add(str(price["type"]))
            elif price["type"] == "ENERGY" and is_large_energy_step(number(price.get("step_size"))):
                terms.add("step_size of ENERGY")
    return frozenset(terms)


def conditions(restrictions: Mapping[str, Any]) -> Conditions:
    """Every restriction that is unknown, unreadable or has no field of its own ends up in `other`."""
    known: dict[str, Any] = {}
    other: set[str] = set()
    for name, value in restrictions.items():
        try:
            field, read = _READERS[name]
            known[field] = read(value)
        except (KeyError, TypeError, ValueError):
            other.add(name)
    return Conditions(**known, other=frozenset(other))


def component(
    kind: ComponentKind,
    raw: Mapping[str, Any],
    applies: Conditions,
    *,
    read_step: Callable[[Any], int | None],
    tax: Tax | None = None,
) -> PriceComponent:
    """OCPI states prices of time per hour, and `step_size` for them in seconds.

    An energy price that is limited to the first 24 hours of a session or longer counts as unlimited.
    """
    until = applies.until_minute
    if kind is ComponentKind.ENERGY and applies.from_minute == 0 and until is not None and until >= MINUTES_PER_DAY:
        applies = replace(applies, until_minute=None)
    price = number(raw.get("price"))
    per_hour = kind in _PER_HOUR
    if price is not None and per_hour:
        price /= 60
    step = read_step(raw.get("step_size")) if per_hour else None
    return PriceComponent(kind, price, number(raw.get("vat")), applies, tax, step)


def step_as_stated(value: Any) -> int | None:
    """Raises for a value that is no number."""
    return None if value is None else int(value)


def step_if_readable(value: Any) -> int | None:
    """None for a value that is no number, and for 0."""
    step = number(value)
    return int(step) if step else None


def is_large_energy_step(step: Any) -> bool:
    """Whether the `step_size` of an energy price, in watt-hours, can make a session noticeably more expensive.

    Raises for a value that cannot be compared with a number.
    """
    return step is not None and not step <= _MAX_ENERGY_STEP_WH


def minimum_price(stated: Mapping[str, Any], *, gross_must_exceed_net: bool) -> PriceComponent:
    """`min_price` with its amounts without and with VAT.

    With `gross_must_exceed_net`, an amount with VAT that is not higher than the one without is none,
    unless it is 0.
    """
    net, gross = number(stated.get("excl_vat")), number(stated.get("incl_vat"))
    if gross is not None and (not gross_must_exceed_net or gross == 0 or net is None or gross > net):
        return PriceComponent(ComponentKind.MINIMUM, gross, tax=Tax.GROSS)
    return PriceComponent(ComponentKind.MINIMUM, net, tax=Tax.NET)


def minimum_amount(amount: Any) -> PriceComponent:
    """`min_price` as a single number, with or without VAT like the other prices of its tariff.

    An unreadable amount makes the price unknown.
    """
    return PriceComponent(ComponentKind.MINIMUM, number(amount))


def _days(names: list[str]) -> frozenset[int]:
    if not isinstance(names, list):
        raise TypeError
    # An empty list restricts nothing.
    return frozenset(_WEEKDAYS[name] for name in names) or EVERY_DAY


def _whole_minutes(seconds: int | Decimal) -> int:
    """Rounded down, so that a fee is never announced later than it starts, and consecutive steps still meet."""
    if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError
    return int(seconds // 60)


def _kilowatts(value: Any) -> Decimal:
    limit = number(value)
    if limit is None:
        raise ValueError
    return limit


_READERS: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "day_of_week": ("days", _days),
    "start_time": ("start", time.fromisoformat),
    "end_time": ("end", time.fromisoformat),
    "start_date": ("valid_from", date.fromisoformat),
    "end_date": ("valid_until", date.fromisoformat),
    "min_duration": ("from_minute", _whole_minutes),
    "max_duration": ("until_minute", _whole_minutes),
    "min_power": ("min_power", _kilowatts),
    "max_power": ("max_power", _kilowatts),
}
