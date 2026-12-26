"""Makes sure that a charger known from several sources is published once."""

import math
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import replace

from .model import ChargingPoint, PowerClass, Site

REGISTER_RADIUS_M = 100
_EARTH_RADIUS_M = 6_371_009

type _Vector = tuple[float, float, float]
type _Cell = tuple[int, int, int]


def without_duplicates(points: Iterable[ChargingPoint], problems: Counter[str]) -> Iterator[ChargingPoint]:
    """Each EVSE ID from one source only, the one that comes first. So the preferred source must come first.

    Points without an EVSE ID are kept. So are several entries of the same source, whose adapter
    knows what they mean. The `point_id` does not count, because several points can share it.
    Points left out are counted in `problems`.
    """
    source_of: dict[str, str] = {}
    for point in points:
        evse_id = point.matching_id
        if evse_id is not None and source_of.setdefault(evse_id, point.source_key) != point.source_key:
            problems["point: also in a preferred source"] += 1
        else:
            yield point


def without_covered_register_entries(
    sites: Sequence[Site],
    registers: Collection[str],
    problems: Counter[str],
    covered_by_unpriced: Collection[str] = (),
) -> list[Site]:
    """Leaves out classes without a price from the given registers near a price of the same speed.

    A register lists chargers without prices and often under another ID or position than the source
    of the price. `registers` contains source keys as in `PowerClass.source_key`. Those also named in
    `covered_by_unpriced` are left out as well near a class of the same speed of any other source,
    with or without a price. The points left out are counted in `problems`.
    """

    def is_open(power_class: PowerClass) -> bool:
        return power_class.tariff is None and power_class.source_key in registers

    # For each speed, the positions of classes by cell of a grid as wide as the radius,
    # so that everything within the radius is in the same cell or in one next to it.
    # With each position the source, or None for a class with a price, which covers every register.
    near: dict[bool, dict[_Cell, set[tuple[_Vector, str | None]]]] = {True: defaultdict(set), False: defaultdict(set)}
    for site in sites:
        position = _vector(site)
        for power_class in site.classes:
            if power_class.tariff is not None or covered_by_unpriced:
                key = None if power_class.tariff is not None else power_class.source_key
                near[power_class.is_fast][_cell(position)].add((position, key))

    def is_covered(position: _Vector, is_fast: bool, register: str) -> bool:
        x, y, z = _cell(position)
        any_source = register in covered_by_unpriced
        return any(
            (source is None or (any_source and source != register)) and math.dist(position, other) <= REGISTER_RADIUS_M
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
            for dz in (-1, 0, 1)
            for other, source in near[is_fast].get((x + dx, y + dy, z + dz), ())
        )

    result: list[Site] = []
    for site in sites:
        position = _vector(site)
        covered = {
            entry
            for entry in {(c.source_key, c.is_fast) for c in site.classes if is_open(c)}
            if is_covered(position, entry[1], entry[0])
        }
        kept = tuple(c for c in site.classes if not (is_open(c) and (c.source_key, c.is_fast) in covered))
        left_out = sum(c.points for c in site.classes) - sum(c.points for c in kept)
        if left_out:
            problems["point: register entry near another charger"] += left_out
        if kept:
            result.append(site if len(kept) == len(site.classes) else replace(site, classes=kept))
    return result


def _vector(site: Site) -> _Vector:
    """The position in metres from the centre of the earth. Over 100 m, the straight line is as long as the arc."""
    latitude, longitude = math.radians(site.latitude), math.radians(site.longitude)
    from_axis = _EARTH_RADIUS_M * math.cos(latitude)
    return from_axis * math.cos(longitude), from_axis * math.sin(longitude), _EARTH_RADIUS_M * math.sin(latitude)


def _cell(position: _Vector) -> _Cell:
    x, y, z = (math.floor(value / REGISTER_RADIUS_M) for value in position)
    return x, y, z
