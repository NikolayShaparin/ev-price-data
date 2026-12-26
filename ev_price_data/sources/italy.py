"""Italy, San Marino and Vatican City: the charging stations of OpenStreetMap, without prices.

One query to an Overpass API server, about 10,000 elements and 5 MB. Price tags are not
read, so the points have no tariffs. OpenStreetMap has no live status either.
"""

import itertools
import json
import logging
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from .. import ocpi
from ..download import LONGEST_PAUSE_SECONDS, DownloadError, download
from ..model import ChargingPoint, Current
from ..tesla import is_operated_by_tesla

SOURCE = "osm"
# Run by the non-profit Private.coffee in Austria, free to use for any project. It asks for a User-Agent
# with the name of the project and a way to contact it, and prefers POST. No other server stands in
# for it: if it fails, the history of this source is used.
SERVER_URL = "https://overpass.private.coffee/api/interpreter"
USER_AGENT = "ev-price-data/1.0 (+https://github.com/NikolayShaparin/ev-price-data)"
# A busy server refuses the query at once, without running it, so asking again costs it little. These are
# the pauses in seconds after such refusals. Patiently, it is asked every 5 minutes for an hour.
_PAUSES = (10, 20, 30)
_PATIENT_PAUSES = (300,) * 12
# After any other failure the server may have run the query, which is expensive for it, so such a
# failure is repeated only once.
_OTHER_PAUSE = 10
_LOG = logging.getLogger(f"ev_price_data.{SOURCE}")
_COUNTRIES = ("SM", "VA", "IT")
# The answer does not say to which area an element belongs, so each area is followed by a count,
# which separates the parts. It also shows that a part is complete.
QUERY = "[out:json][timeout:120];" + "".join(
    f'area["ISO3166-1"="{country}"][admin_level=2];'
    'nwr["amenity"="charging_station"](area);out meta center;out count;'
    for country in _COUNTRIES
)
TIME_ZONE = "Europe/Rome"

# For each socket type its current and the highest power that is plausible for it, in kW.
_SOCKETS: dict[str, tuple[Current, float]] = {
    **dict.fromkeys(("type2", "type2_cable", "type3", "type3c", "tesla_destination", "tesla_standard"), (Current.AC, 44)),
    **dict.fromkeys(("type1", "type1_cable"), (Current.AC, 19.4)),
    **dict.fromkeys(("type3a", "type3a_cable", "scame"), (Current.AC, 7.4)),
    **dict.fromkeys(("schuko", "typee", "typel", "domestic"), (Current.AC, 4)),
    **dict.fromkeys(("cee_blue", "cee_red_16a", "cee_red_32a", "cee_red_63a", "cee_red_125a"), (Current.AC, 90)),
    **dict.fromkeys(("type2_combo", "type2_combo_cable", "ccs", "type1_combo", "chademo"), (Current.DC, 1000)),
    **dict.fromkeys(("tesla_supercharger", "tesla_supercharger_ccs", "nacs", "mcs"), (Current.DC, 1000)),
}
_CAR_SOCKETS = frozenset(
    "type1 type1_cable type2 type2_cable type2_combo type2_combo_cable type1_combo ccs chademo type3 type3c nacs"
    " tesla_destination tesla_standard tesla_supercharger tesla_supercharger_ccs".split()
)
_TWO_WHEELER_SOCKETS = ("bosch", "shimano", "ropd", "yamaha", "device", "usb")
_EBIKE_NAME = re.compile(r"\be-?bikes?\b|bike-energy", re.IGNORECASE)
_MAX_POINTS = 50
# Numbers that are more often a power in kW than a count.
_USUAL_POWERS = frozenset({11, 22, 43, 44, 50})
_POWER = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kw|kva|w)?", re.IGNORECASE)


@dataclass(frozen=True)
class _Element:
    country: str
    raw: Mapping[str, Any]
    tags: Mapping[str, str]


class _Skip(Exception):
    """The element cannot be used, for the reason given."""


def download_file(
    directory: Path,
    others_done: threading.Event | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> Path:
    """Sends the query and returns the path of the answer. It is checked only when it is read.

    A server that is too busy is asked again after a pause. With `others_done`, it is asked patiently,
    but only until that is set: then one last time.
    """
    target = directory / "charging_stations.json"
    form = urlencode({"data": QUERY}).encode("ascii")
    address = urlsplit(SERVER_URL)
    name = f"{address.hostname}{address.path}"
    pauses = _PAUSES if others_done is None else _PATIENT_PAUSES
    refusals, repeated, last = 0, False, False
    for attempt in itertools.count(1):
        try:
            download(SERVER_URL, target, data=form, user_agent=USER_AGENT, attempts=1)
            return target
        except DownloadError as error:
            problem = error.__cause__ or error
            requested = error.requested_pause or 0
            refused = error.status == 429 or (error.status == 504 and "too busy" in error.body.lower())
            if refused:
                give_up = refusals == len(pauses)
            else:
                give_up = repeated or (error.status is not None and error.status < 500)
            if last or give_up or requested > LONGEST_PAUSE_SECONDS:
                message = f"{SERVER_URL}: {problem} (attempt {attempt})"
                raise DownloadError(message, error.status) from problem
            if refused:
                pause = max(pauses[refusals], requested)
                refusals += 1
            else:
                pause = max(_OTHER_PAUSE, requested)
                repeated = True
            status = "none" if error.status is None else error.status
            _LOG.info("%s: retry in %.0f s, status %s, %s, attempt %d", name, pause, status, problem, attempt)
            if others_done is None or not refused:
                sleep(pause)
                last = others_done is not None and others_done.is_set()
                continue
            # The part of the pause that is kept even if the other sources are read.
            least = max(_PAUSES[0], requested)
            sleep(least)
            last = others_done.wait(pause - least)
            if last:
                _LOG.info("%s: the other sources are read, asking one last time", name)
    raise AssertionError("unreachable")


def data_time(path: Path) -> datetime:
    """The moment to which the data of the answer refers."""
    return _answer(path)[0]


def read_points(path: Path, problems: Counter[str]) -> Iterator[ChargingPoint]:
    """All usable charging points, those of Tesla included.

    Elements that are left out are counted in `problems` by reason. Raises ValueError if the answer
    is not complete.
    """
    elements = _answer(path)[1]
    listed = {(e.raw.get("type"), e.raw.get("id")) for e in elements}
    for element in elements:
        try:
            yield from _points(element, listed)
        except _Skip as reason:
            problems[str(reason)] += 1


def _answer(path: Path) -> tuple[datetime, list[_Element]]:
    with path.open("rb") as file:
        answer = json.load(file)
    if not isinstance(answer, dict):
        raise ValueError("Not an answer of the Overpass API")
    # The server reports a query that ran out of time or memory with a remark beside a partial result.
    if "remark" in answer:
        raise ValueError(f"The query failed: {answer['remark']}")
    try:
        moment = datetime.fromisoformat(answer["osm3s"]["timestamp_osm_base"])
        entries = list(answer["elements"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("The answer has no data time or no elements") from error
    if moment.tzinfo is None:
        raise ValueError("Data time without time zone")

    elements: dict[tuple[Any, Any], _Element] = {}
    countries = iter(_COUNTRIES)
    country = next(countries)
    size = 0
    for entry in entries:
        if entry.get("type") != "count":
            tags = entry.get("tags") or {}
            elements.setdefault((entry.get("type"), entry.get("id")), _Element(country or "", entry, tags))
            size += 1
            continue
        if country is None or int(entry["tags"]["total"]) != size:
            raise ValueError("The parts of the answer do not match their counts")
        if country == "IT" and not size:
            raise ValueError("No element in Italy")
        country, size = next(countries, None), 0
    if country is not None or size:
        raise ValueError("The answer is incomplete")
    return moment, list(elements.values())


def _points(element: _Element, listed: set[tuple[Any, Any]]) -> list[ChargingPoint]:
    raw, tags = element.raw, element.tags
    _check_usable(tags)
    # A relation can group stations that are listed themselves, which would count them twice.
    if any((m.get("type"), m.get("ref")) in listed for m in raw.get("members") or []):
        raise _Skip("element: its members are listed themselves")
    if raw.get("type") not in ("node", "way", "relation") or not isinstance(raw.get("id"), int):
        raise _Skip("element: no ID")
    position = raw if raw["type"] == "node" else raw.get("center")
    ids = [i.strip() for i in re.split("[;,]", tags.get("ref:EU:EVSE", "")) if any(c.isalnum() for c in i)]
    try:
        first = ChargingPoint(
            source=SOURCE,
            country=element.country,
            time_zone=TIME_ZONE,
            latitude=float(position["lat"]),
            longitude=float(position["lon"]),
            point_id=f"{raw['type']}/{raw['id']}",
            site_name=_text(tags.get("name")),
            updated=_moment(raw.get("timestamp")),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise _Skip("element: unreadable position") from error
    first = replace(first, operator=_operator(tags, first))

    # A Tesla ID marks every point of the element, so that none of them stays.
    tesla_id = next((i for i in ids if is_operated_by_tesla(replace(first, operator=None, evse_id=i))), None)
    return [
        replace(first, power_kw=power, current=current, evse_id=tesla_id or (ids[n] if n < len(ids) else None))
        for n, (power, current) in enumerate(_outlets(tags, len(ids)))
    ]


def _check_usable(tags: Mapping[str, str]) -> None:
    if tags.get("access") in ("private", "no", "permit"):
        raise _Skip("element: not open to the public")
    if (
        any(tags.get(key) == "yes" for key in ("disused", "abandoned"))
        or tags.get("disused:amenity") == "charging_station"
        or tags.get("operational_status") in ("closed", "non-operational")
    ):
        raise _Skip("element: disused")
    if any(tags.get(key) not in (None, "no") for key in ("planned", "proposed", "construction")):
        raise _Skip("element: planned or under construction")

    motorcar = tags.get("motorcar")
    if motorcar in ("yes", "designated"):
        return
    if motorcar == "no" or "no" in (tags.get("motor_vehicle"), tags.get("vehicle")):
        raise _Skip("element: not for cars")
    sockets = {key.split(":")[1].lower() for key, value in tags.items() if key.startswith("socket:") and value != "no"}
    if sockets & _CAR_SOCKETS:
        return
    two_wheelers = (
        any(tags.get(key) in ("yes", "designated", "only") for key in ("bicycle", "scooter"))
        or tags.get("charging_station") in ("bicycle", "pedelec")
        or any(_EBIKE_NAME.search(tags.get(key, "")) for key in ("name", "brand", "operator"))
        or (sockets and all(s.startswith(_TWO_WHEELER_SOCKETS) for s in sockets))
    )
    if two_wheelers:
        raise _Skip("element: only for bicycles, scooters or devices")
    if "pantograph" in sockets or tags.get("bus") == "designated":
        raise _Skip("element: not for cars")


def _operator(tags: Mapping[str, str], point: ChargingPoint) -> str | None:
    """`operator`, else `network`, else `brand`: who runs the station, the network it belongs to, and
    last the brand, which is sometimes that of the hardware.

    A Tesla name in any of the three comes first, because Tesla's stations are removed by their
    operator, and some are tagged with a host as operator. A Supercharger socket without any of
    the three names means Tesla as well.
    """
    names = [
        name
        for key in ("operator", "network", "brand")
        for part in tags.get(key, "").split(";")
        if (name := _text(part)) is not None
    ]
    for name in names:
        if is_operated_by_tesla(replace(point, operator=name)):
            return name
    if names:
        return names[0]
    if any(k.startswith("socket:tesla_supercharger") and v not in ("no", "0") for k, v in tags.items()):
        return "Tesla Supercharger"
    return None


def _outlets(tags: Mapping[str, str], ids: int) -> list[tuple[float | None, Current | None]]:
    """Power and current of each point of an element, the strongest first.

    Sockets of the same current and power are taken for alternatives at the same points, so their
    number is that of the most frequent type. Different powers or currents give different points.
    `capacity` is the number of points: if the sockets give more, the strongest are taken, and if
    they give fewer, the weakest is repeated. It is ignored if it is implausible: above 50, more
    than twice what counted sockets give, or, without counted sockets, a usual power in kW.
    """
    capacity = _count(tags.get("capacity"))
    known: dict[tuple[Current, float], int] = {}
    unknown: dict[Current, int] = {}
    counted = True
    types = {key.split(":")[1] for key in tags if key.startswith("socket:")}
    for name in sorted(types):
        socket = _SOCKETS.get(name.lower())
        value = tags.get(f"socket:{name}")
        if socket is None or value in ("no", "0"):
            continue
        current, highest = socket
        count = _count(value)
        if count in _USUAL_POWERS and count != capacity:
            count = None
        counted = counted and count is not None
        for power, number in _powers(tags.get(f"socket:{name}:output"), count or 1, highest):
            if power is None:
                unknown[current] = max(unknown.get(current, 0), number)
            else:
                known[current, power] = max(known.get((current, power), 0), number)

    outlets: list[tuple[float | None, Current | None]] = []
    for current in (Current.DC, Current.AC):
        powers = sorted((p for c, p in known if c is current), reverse=True)
        of_current = [(p, current) for p in powers for _ in range(known[current, p])]
        # Sockets of unknown power add points only beyond those of known power.
        of_current += [(None, current)] * (unknown.get(current, 0) - len(of_current))
        outlets += of_current

    if capacity is not None:
        if outlets and counted:
            plausible = capacity <= 2 * len(outlets)
        else:
            plausible = capacity not in _USUAL_POWERS
        if plausible:
            last = outlets[-1] if outlets else (None, None)
            return (outlets + [last] * capacity)[:capacity]
    return outlets[:_MAX_POINTS] or [(None, None)] * min(max(ids, 1), _MAX_POINTS)


def _count(value: str | None) -> int | None:
    """None unless it is a whole number from 1 to 50."""
    text = (value or "").strip()
    number = int(text) if len(text) <= 3 and text.isascii() and text.isdigit() else 0
    return number if 1 <= number <= _MAX_POINTS else None


def _powers(text: str | None, sockets: int, highest: float) -> list[tuple[float | None, int]]:
    """The power of the sockets of one type in kW, with their number.

    Several different values are assigned only if there is one for each socket.
    """
    values = [_power(part, highest) for part in (text or "").split(";")]
    if len(set(values)) == 1:
        return [(values[0], sockets)]
    if len(values) == sockets:
        return [(value, 1) for value in values]
    return [(None, sockets)]


def _power(text: str, highest: float) -> float | None:
    """In kW. A number without a unit is in kW up to 500 and in watts from 1000. kVA count as kW."""
    match = _POWER.fullmatch(text.strip())
    if match is None:
        return None
    number = float(match[1].replace(",", "."))
    unit = (match[2] or "").lower()
    if unit == "w" or (not unit and number >= 1000):
        number /= 1000
    elif not unit and number > 500:
        return None
    return number if 1 <= number <= highest else None


def _text(value: str | None) -> str | None:
    return (value or "").strip() or None


def _moment(text: Any) -> datetime | None:
    return ocpi.changed(text, naive_is_utc=False)
