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
    sites: Sequence[Site], registers: Collection[str], problems: Counter[str]
) -> list[Site]:
    """Leaves out classes without a price from the given registers near a price of the same speed.

    A register lists chargers without prices and often under another ID or position than the source
    of the price. `registers` contains source keys as in `PowerClass.source_key`. The points left
    out are counted in `problems`.
    """

    def is_open(power_class: PowerClass) -> bool:
        return power_class.tariff is None and power_class.source_key in registers

    # For each speed, the positions of priced classes by cell of a grid as wide as the radius,
    # so that everything within the radius is in the same cell or in one next to it.
    priced: dict[bool, dict[_Cell, set[_Vector]]] = {True: defaultdict(set), False: defaultdict(set)}
    for site in sites:
        position = _vector(site)
        for is_fast in {c.is_fast for c in site.classes if c.tariff is not None}:
            priced[is_fast][_cell(position)].add(position)

    def is_covered(position: _Vector, is_fast: bool) -> bool:
        x, y, z = _cell(position)
        return any(
            math.dist(position, other) <= REGISTER_RADIUS_M
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
            for dz in (-1, 0, 1)
            for other in priced[is_fast].get((x + dx, y + dy, z + dz), ())
        )

    result: list[Site] = []
    for site in sites:
        position = _vector(site)
        covered = {
            is_fast for is_fast in {c.is_fast for c in site.classes if is_open(c)} if is_covered(position, is_fast)
        }
        kept = tuple(c for c in site.classes if not (is_open(c) and c.is_fast in covered))
        left_out = sum(c.points for c in site.classes) - sum(c.points for c in kept)
        if left_out:
            problems["point: register entry near a price"] += left_out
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
