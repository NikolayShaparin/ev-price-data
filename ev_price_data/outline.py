"""Whether a position is inside the outline of a country.

An outline is a ring of (latitude, longitude) corners; the last one connects to the first.
"""

import math
from collections.abc import Sequence
from itertools import pairwise

_KM_PER_DEGREE = 111.2

type Ring = Sequence[tuple[float, float]]


def is_inside(ring: Ring, latitude: float, longitude: float) -> bool:
    """Whether a ray eastward from the position crosses the ring an odd number of times."""
    inside = False
    for (lat1, lon1), (lat2, lon2) in pairwise((*ring, ring[0])):
        if (lat1 > latitude) != (lat2 > latitude):
            inside ^= longitude < lon1 + (lon2 - lon1) * (latitude - lat1) / (lat2 - lat1)
    return inside


def is_inside_or_near(rings: Sequence[Ring], latitude: float, longitude: float, margin_km: float) -> bool:
    """Whether the position is inside one of the rings or at most `margin_km` away from one."""
    return any(is_inside(ring, latitude, longitude) for ring in rings) or any(
        _km_to_segment(latitude, longitude, start, end) <= margin_km
        for ring in rings
        for start, end in pairwise((*ring, ring[0]))
    )


def _km_to_segment(latitude: float, longitude: float, start: tuple[float, float], end: tuple[float, float]) -> float:
    """Distance on a flat map around the position, which is exact enough over a few kilometres."""
    km_east = _KM_PER_DEGREE * math.cos(math.radians(latitude))
    ax, ay = (start[1] - longitude) * km_east, (start[0] - latitude) * _KM_PER_DEGREE
    dx, dy = (end[1] - start[1]) * km_east, (end[0] - start[0]) * _KM_PER_DEGREE
    length = dx * dx + dy * dy
    share = 0.0 if length == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / length))
    return math.hypot(ax + share * dx, ay + share * dy)
