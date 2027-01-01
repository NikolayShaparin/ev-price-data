"""Lithuania: the national access point for charging points, operated by AB Via Lietuva.

OCPI 2.3.0: the locations in pages, all tariffs in one file. Times have no time zone and are local.
"""

import json
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from email.message import Message
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .. import ocpi
from ..download import download
from ..model import ChargingPoint, Current, RawTariff, Tax
from ..operators import Operator, tariffs_of_listed_operator

SOURCE = "vialietuva"
PAGE_URL = "https://ev.vialietuva.lt/en/data-provision"
LOCATIONS_URL = "https://ev.vialietuva.lt/ocpi/2.3.0/locations"
TARIFFS_URL = "https://ev.vialietuva.lt/ocpi/2.3.0/tariffs"
PAGE_SIZE = 1000
# The server refuses the standard name of Python with status 403.
_USER_AGENT = "ev-price-data/1.0"
# Far more than a country of this size can have; a wrong total must not cause endless requests.
_MAX_LOCATIONS = 100_000

_CHECKED = date(2027, 1, 1)

OPERATORS: dict[str, Operator] = {
    "LT*ELD": Operator(
        _CHECKED,
        "With 21% added, equal to its prices including VAT (https://www.eldrive.eu/lt-lt/pricing).",
        {Current.AC: {0: Decimal("0.35")}, Current.DC: {0: Decimal("0.45")}},
    ),
    "LT*008": Operator(
        _CHECKED,
        "Eleport. With 21% added, equal to its prices (https://eleport.com/lt/ikrovimas/), except for 0.48 EUR at"
        " two sites where the page says 0.49.",
        {Current.AC: {0: Decimal("0.39")}, Current.DC: {0: Decimal("0.41")}},
        amounts=frozenset(map(Decimal, ("0.39", "0.41", "0.45", "0.46", "0.49"))),
    ),
    "LT*LLT": Operator(
        _CHECKED,
        "Lidl. With 21% added, AC equals its price and DC is 1 ct above it"
        " (https://www.lidl.lt/c/e-mobilumas/s10024740).",
        {Current.AC: {0: Decimal("0.36")}, Current.DC: {0: Decimal("0.43")}},
    ),
    "LT*IGN": Operator(
        _CHECKED,
        "Ignitis. With 21% added, within its range of prices and equal to its blocking fee, which it names for all"
        " DC chargers (https://ignitison.lt/kainos). AC has no price, as the page names only a range.",
        {Current.DC: {45: Decimal("0.32"), 150: Decimal("0.39")}},
        has_blocking_fee=True,
    ),
}
"""Operators whose tariffs are used, by party."""

_ZONE = ZoneInfo("Europe/Vilnius")
# The source has only chargers in Lithuania, so a rough area is enough to find wrong positions.
_LATITUDES = (53.8, 56.5)
_LONGITUDES = (20.9, 26.9)
_TAXES = {"YES": Tax.GROSS, "NO": Tax.NET}
_GONE = ("REMOVED", "PLANNED")
# How far ahead of the time of the run a change can be dated and still count, for clocks that are off.
_CLOCK_TOLERANCE = timedelta(days=1)

type _Tariffs = Mapping[str, ocpi.DatedTariff | None]
"""By ID alone, as locations refer to tariffs of other parties. None for an ID that occurs twice."""


class _Skip(Exception):
    """The point cannot be used, for the reason given."""


def download_files(directory: Path) -> tuple[list[Path], Path]:
    """Downloads all files, one after the other, and returns their paths: pages of locations, tariffs.

    Raises if a page cannot be downloaded or the number of locations is not stated, because a part of
    the list would look like chargers that are gone.
    """
    pages: list[Path] = []
    offset, total = 0, 1
    # The offset counts entries before filtering, so a page can be short or empty, and the server's link
    # to the next page is malformed.
    while offset < total:
        page = directory / f"locations-{offset}.json"
        url = f"{LOCATIONS_URL}?offset={offset}&limit={PAGE_SIZE}"
        total = _total(download(url, page, user_agent=_USER_AGENT, compressed=True))
        pages.append(page)
        offset += PAGE_SIZE
    tariffs = directory / "tariffs.json"
    download(TARIFFS_URL, tariffs, user_agent=_USER_AGENT, compressed=True)
    return pages, tariffs


def data_time(location_pages: Sequence[Path], tariffs: Path, now: datetime) -> datetime:
    """The newest change of any entry, as the files state no time for their data.

    Dates in the future are wrong, and one of them would hide for years that the data stands still.
    """
    times = [_moment(entry.get("last_updated")) for entry in _data(tariffs) if isinstance(entry, dict)]
    for page in location_pages:
        for location in _data(page):
            times += (_moment(entry.get("last_updated")) for entry in _with_parts(location))
    newest = max((time for time in times if time is not None and time <= now + _CLOCK_TOLERANCE), default=None)
    if newest is None:
        raise ValueError("No readable last_updated")
    return newest


def read_points(location_pages: Sequence[Path], tariffs: Path, problems: Counter[str]) -> Iterator[ChargingPoint]:
    """All usable charging points, those of Tesla included.

    Points that are left out and tariffs that cannot be used are counted in `problems` by reason.
    """
    by_id = _tariffs(_data(tariffs), problems)
    gone: set[int] = set()
    entries: list[tuple[ChargingPoint, datetime | None]] = []
    for page in location_pages:
        for location in _data(page):
            for evse in ocpi.evses_of(location, problems):
                try:
                    point = _point(location, evse, by_id, problems)
                except _Skip as reason:
                    problems[str(reason)] += 1
                    continue
                if evse.get("status") in _GONE:
                    gone.add(id(point))
                entries.append((point, _moment(evse.get("last_updated"))))
    # Removed entries take part, so that an older entry of the same point does not come back.
    for point in ocpi.newest_per_evse_id(entries, problems):
        if id(point) in gone:
            problems["point: removed or planned"] += 1
        else:
            yield point


def _total(headers: Message) -> int:
    stated = str(headers.get("X-Total-Count", "")).strip()
    if not stated.isdecimal() or not 0 < int(stated) <= _MAX_LOCATIONS:
        raise ValueError(f"No usable X-Total-Count: {stated!r}")
    return int(stated)


def _data(path: Path) -> list[Any]:
    """The entries of a response in the envelope of OCPI."""
    with path.open("rb") as file:
        content = json.load(file, parse_float=Decimal)
    data = content.get("data") if isinstance(content, dict) else None
    # 1000 to 1999 mean success.
    if not isinstance(data, list) or content.get("status_code", 1000) not in range(1000, 2000):
        raise ValueError(f"Not a list of data: {path.name}")
    return data


def _with_parts(location: Any) -> Iterator[Mapping[str, Any]]:
    """The location, its EVSEs and their connectors, as far as they are objects."""
    if not isinstance(location, dict):
        return
    yield location
    for evse in ocpi.evses_of(location, Counter()):
        if isinstance(evse, dict):
            yield evse
            yield from ocpi.connectors_of(evse)


def _point(location: Mapping[str, Any], evse: Any, tariffs: _Tariffs, problems: Counter[str]) -> ChargingPoint:
    if not isinstance(evse, dict):
        raise _Skip("point: unreadable")
    country_code, party_id = ocpi.text(location.get("country_code")), ocpi.text(location.get("party_id"))
    if country_code is None or party_id is None:
        raise _Skip("point: no operator")
    party = f"{country_code}*{party_id}"
    latitude, longitude = _position(location.get("coordinates"))
    connectors = ocpi.connectors_of(evse)
    power, current = ocpi.strongest(
        (ocpi.power_kw(c.get("max_electric_power")), ocpi.current(c.get("power_type"))) for c in connectors
    )
    used: tuple[RawTariff, ...] = ()
    updated = None
    if evse.get("status") not in _GONE:
        used, updated = tariffs_of_listed_operator(
            OPERATORS,
            [_named_by(connector, tariffs) for connector in connectors],
            country="LT",
            party=party,
            power_kw=power,
            current=current,
            problems=problems,
        )
    operator = location.get("operator")
    return ChargingPoint(
        source=SOURCE,
        country="LT",
        time_zone=_ZONE.key,
        latitude=latitude,
        longitude=longitude,
        # No `point_id`, as it is only for the live status, which is not requested for this source.
        evse_id=ocpi.text(evse.get("evse_id")),
        operator=ocpi.text(operator.get("name")) if isinstance(operator, dict) else None,
        party=party,
        site_name=ocpi.text(location.get("name")),
        power_kw=power,
        current=current,
        updated=updated or _moment(evse.get("last_updated")),
        tariffs=used,
    )


def _position(coordinates: Any) -> tuple[float, float]:
    try:
        latitude, longitude = float(coordinates["latitude"]), float(coordinates["longitude"])
    except (KeyError, TypeError, ValueError) as error:
        raise _Skip("point: unreadable position") from error
    if not ocpi.is_within(latitude, longitude, _LATITUDES, _LONGITUDES):
        raise _Skip("point: position not in Lithuania")
    return latitude, longitude


def _named_by(connector: Mapping[str, Any], tariffs: _Tariffs) -> list[ocpi.DatedTariff | None]:
    named = connector.get("tariff_ids") or []
    if not isinstance(named, list):
        return [None]
    return [tariffs.get(str(tariff_id)) for tariff_id in named]


def _tariffs(entries: Iterable[Any], problems: Counter[str]) -> _Tariffs:
    result: dict[str, ocpi.DatedTariff | None] = {}
    for raw in entries:
        tariff_id = raw.get("id") if isinstance(raw, dict) else None
        if tariff_id is None:
            problems["tariff: no ID"] += 1
            continue
        key = str(tariff_id)
        if key in result:
            problems["tariff: ID occurs twice"] += 1
            result[key] = None
            continue
        party = f"{raw.get('country_code')}*{raw.get('party_id')}"
        unknown = ocpi.DatedTariff(ocpi.UNKNOWN_TARIFF, None, party)
        # The lowest prices are in euros, so an amount in another currency cannot be compared with them.
        if raw.get("currency") != "EUR":
            problems["tariff: not in euros"] += 1
            result[key] = unknown
            continue
        try:
            result[key] = ocpi.DatedTariff(_tariff(raw), _moment(raw.get("last_updated")), party)
        except (AttributeError, KeyError, TypeError, ValueError):
            problems["tariff: unreadable"] += 1
            result[key] = unknown
    return result


def _tariff(raw: Mapping[str, Any]) -> RawTariff:
    elements = ocpi.without_reservations(raw["elements"])
    components = ocpi.price_components(elements)
    if (minimum := raw.get("min_price")) is not None:
        components.append(ocpi.minimum_amount(minimum))
    return RawTariff(
        currency=raw["currency"],
        components=tuple(components),
        tax=_TAXES.get(str(raw.get("tax_included")), Tax.UNSTATED),
        use=ocpi.tariff_use(raw.get("type")),
        valid_from=_limit(raw.get("start_date_time")),
        valid_until=_limit(raw.get("end_date_time")),
        unsupported=ocpi.unsupported_terms(elements),
    )


def _limit(text: Any) -> datetime | None:
    moment = ocpi.local_moment(text, _ZONE)
    if text and moment is None:
        raise ValueError(f"Unreadable validity: {text}")
    return moment


def _moment(text: Any) -> datetime | None:
    """The time of a change."""
    moment = ocpi.local_moment(text, _ZONE)
    return None if moment is None or ocpi.is_placeholder(moment) else moment
