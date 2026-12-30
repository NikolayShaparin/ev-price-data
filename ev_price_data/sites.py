"""Combines charging points into sites."""

from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from .model import ChargingPoint, Current, PowerClass, Site, Tariff, Window
from .prices import price_of
from .text import repaired


def build_sites(
    points: Iterable[ChargingPoint],
    now: datetime,
    units_per_euro: Mapping[str, Decimal],
    secondary: Collection[str] = (),
) -> list[Site]:
    """One site per operator and position, in an order that does not depend on that of the points.

    Every point is counted, so points operated by Tesla and duplicates must be removed before.
    The operator and name of a site are taken from points of the source keys in `secondary` only
    if no other point of the site has one.
    """
    by_site: dict[tuple[float, float, str], list[ChargingPoint]] = defaultdict(list)
    for point in points:
        operator = (_operator(point) or "").casefold()
        # Five decimals are about one metre.
        # Adding zero turns -0.0 into 0.0.
        by_site[round(point.latitude, 5) + 0.0, round(point.longitude, 5) + 0.0, operator].append(point)

    # Many points share their tariffs, and evaluating them takes most of the time.
    known: dict[tuple[object, ...], Tariff | None] = {}

    def tariff_of(point: ChargingPoint) -> Tariff | None:
        key = (
            point.source_key,
            point.country,
            point.time_zone,
            point.party,
            point.operator,
            point.power_kw,
            point.tariffs,
        )
        if key not in known:
            known[key] = price_of(point, now, units_per_euro)
        return known[key]

    def text_of(members: list[ChargingPoint], value: Callable[[ChargingPoint], str | None]) -> str | None:
        first = _most_common(value(p) for p in members if p.source_key not in secondary)
        return first or _most_common(map(value, members))

    def site(latitude: float, longitude: float, members: list[ChargingPoint]) -> Site:
        time_zone = _most_common(p.time_zone for p in members)
        country = _most_common(p.country for p in members)
        assert time_zone is not None and country is not None
        has_one_zone = all(p.time_zone == time_zone for p in members)

        def tariff_at_site(point: ChargingPoint) -> Tariff | None:
            tariff = tariff_of(replace(point, time_zone=time_zone))
            # If the points contradict each other about the time zone, a time of day has no certain meaning.
            return tariff if tariff is None or has_one_zone or _applies_always(tariff) else None

        return Site(
            latitude=latitude,
            longitude=longitude,
            country=country,
            time_zone=time_zone,
            operator=text_of(members, _operator),
            name=text_of(members, _name),
            classes=_power_classes(members, tariff_of if has_one_zone else tariff_at_site),
        )

    return [
        site(latitude, longitude, members)
        for (latitude, longitude, _), members in sorted(by_site.items(), key=lambda entry: entry[0])
    ]


def _applies_always(tariff: Tariff) -> bool:
    windows = {price.window for price in tariff.prices} | {fee.window for fee in tariff.fees}
    return windows == {Window()}


def _operator(point: ChargingPoint) -> str | None:
    return _text(point.operator) or _text(point.party)


def _name(point: ChargingPoint) -> str | None:
    # The operator is not repaired, because prices and favourites depend on its exact name.
    name = _text(point.site_name)
    return None if name is None else _text(repaired(name))


def _text(value: str | None) -> str | None:
    """Without outer spaces and lone surrogates, which cannot be written as UTF-8. None if nothing is left."""
    return (value or "").encode("utf-8", "ignore").decode("utf-8").strip() or None


def _most_common(values: Iterable[str | None]) -> str | None:
    """The most frequent value that is not empty, and among equally frequent ones the first in the alphabet."""
    counts = Counter(v for v in values if v)
    return min(counts, key=lambda v: (-counts[v], v), default=None)


def _power_classes(
    points: Iterable[ChargingPoint], tariff_of: Callable[[ChargingPoint], Tariff | None]
) -> tuple[PowerClass, ...]:
    by_class: dict[tuple[float | None, Current | None, Tariff | None, str], list[ChargingPoint]] = defaultdict(list)
    for point in points:
        by_class[_power(point), point.current, tariff_of(point), point.source_key].append(point)
    classes = [
        PowerClass(
            source_key=source_key,
            points=len(members),
            power_kw=power,
            current=current,
            tariff=tariff,
            updated=_oldest([p.updated for p in members]),
            point_ids=tuple(sorted({p.point_id for p in members if p.point_id})),
        )
        for (power, current, tariff, source_key), members in by_class.items()
    ]
    return tuple(sorted(classes, key=lambda c: (-(c.power_kw or 0), c.source_key, c.point_ids, repr(c))))


def _oldest(times: list[datetime | None]) -> datetime | None:
    known = [time for time in times if time is not None]
    return min(known) if len(known) == len(times) else None


def _power(point: ChargingPoint) -> float | None:
    """In steps of 0.1 kW. None if that is zero, which stands for a missing value, or if it is no power."""
    power = point.power_kw
    return (round(power, 1) or None) if power is not None and 0 < power < float("inf") else None
