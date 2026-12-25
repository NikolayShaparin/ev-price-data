"""Removes the charging points operated by Tesla, Superchargers as well as destination chargers."""

import re
from collections import Counter
from collections.abc import Iterable, Iterator

from .model import ChargingPoint, normalise_evse_id

# The code of the operator is the same in all countries. The country code before it can be missing.
_PARTY = re.compile(r"([A-Z]{2})?TSL")

# An operator is Tesla if its name consists of "Tesla" followed only by such words.
# Many unrelated companies have the same first name, for example Czech and Slovak ones founded as "Tesla".
_FURTHER_WORDS = frozenset(
    # Business
    "motors charging charger chargers supercharger superchargers supercharging destination network partner"
    # Legal forms
    " inc incorporated llc ltd limited international gmbh ag se bv nv b v n sarl sàrl sas srl s r l bvba sl slu"
    " ab as aps oy sp z o oo kft doo"
    # Countries
    " europe eu germany deutschland france netherlands nederland the belgium belgië belgique switzerland schweiz suisse"
    " austria österreich italy italia spain españa portugal poland polska czech republic czechia denmark danmark sweden"
    " sverige norway norge finland luxembourg ireland uk united kingdom hungary slovenia slovakia croatia romania"
    " bulgaria greece estonia latvia lithuania iceland".split()
)


def without_tesla(points: Iterable[ChargingPoint], problems: Counter[str]) -> Iterator[ChargingPoint]:
    """The points of all other operators. Those left out are counted in `problems`."""
    for point in points:
        if is_operated_by_tesla(point):
            problems["point: operated by Tesla"] += 1
        else:
            yield point


def is_operated_by_tesla(point: ChargingPoint) -> bool:
    """Decided by operator, party, EVSE ID and source.

    The name of the site does not count, because other operators can be located at a Tesla site.
    """
    return (
        _is_tesla_name(point.operator)
        or _PARTY.fullmatch(normalise_evse_id(point.party or "") or "") is not None
        or _PARTY.match(point.matching_id or "") is not None
        or "tesla" in _words(point.source_key)
    )


def _is_tesla_name(operator: str | None) -> bool:
    words = _words(operator or "")
    return words[:1] == ["tesla"] and _FURTHER_WORDS.issuperset(words[1:])


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())
