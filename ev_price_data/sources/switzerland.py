"""Switzerland and Liechtenstein: charging data of the Swiss Federal Office of Energy (SFOE), "ich tanke strom".

The locations and tariffs of the connected operators through an interface that follows OCPI 2.3, read
page by page. Using the data requires naming the source; commercial use requires permission.
"""

import json
import math
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any

from .. import ocpi
from ..download import download
from ..model import (
    ChargingPoint,
    ComponentKind,
    Conditions,
    Current,
    PriceComponent,
    RawTariff,
    TariffUse,
    Tax,
)
from ..vat import Reading

SOURCE = "sfoe"
BASE_URL = "https://api.emobility-prod.prometheon.bfe.admin.ch/ocpi"
PAGE_SIZE = 1000
"""The most objects that the interface delivers in one request."""

_MAX_PAGES = 200
_PLAUSIBLE_KW = (1, 2000)
_NOT_IN_USE = {"REMOVED", "PLANNED"}
_TIME_ZONES = {"CH": "Europe/Zurich", "LI": "Europe/Vaduz"}

# Latitude and longitude of the corners of Liechtenstein. In the west the border is the Rhine.
_LIECHTENSTEIN = (
    (47.0600, 9.4800), (47.0750, 9.4900), (47.1000, 9.5070), (47.1400, 9.5070), (47.1700, 9.4970),
    (47.2100, 9.4975), (47.2450, 9.5300), (47.2710, 9.5300), (47.2400, 9.5580), (47.2200, 9.6000),
    (47.1900, 9.6080), (47.1300, 9.6330), (47.0900, 9.6360), (47.0550, 9.6080), (47.0480, 9.5600),
)  # fmt: skip

# Corners of an area that contains Switzerland. It reaches a few kilometres beyond the border, so that
# no Swiss point is lost, and therefore also contains neighbouring places.
_SWITZERLAND = (
    (46.12, 5.94), (46.27, 5.94), (46.31, 6.03), (46.42, 6.04), (46.58, 6.08), (46.76, 6.38), (46.92, 6.42),
    (47.01, 6.60), (47.17, 6.72), (47.30, 6.92), (47.38, 6.82), (47.46, 6.85), (47.53, 6.98), (47.52, 7.15),
    (47.49, 7.20), (47.52, 7.40), (47.60, 7.50), (47.62, 7.65), (47.60, 7.70), (47.57, 7.72), (47.59, 7.85),
    (47.58, 7.95), (47.62, 8.10), (47.64, 8.25), (47.62, 8.35), (47.68, 8.38), (47.72, 8.39), (47.79, 8.45),
    (47.83, 8.55), (47.82, 8.73), (47.73, 8.77), (47.72, 8.87), (47.69, 9.00), (47.68, 9.20), (47.59, 9.40),
    (47.54, 9.57), (47.48, 9.66), (47.39, 9.69), (47.32, 9.62), (47.25, 9.58), (47.07, 9.58), (47.08, 9.65),
    (47.07, 9.90), (46.99, 10.15), (47.01, 10.30), (46.99, 10.45), (46.88, 10.50), (46.64, 10.52),
    (46.52, 10.49), (46.54, 10.30), (46.63, 10.25), (46.56, 10.08), (46.48, 10.18), (46.33, 10.19),
    (46.21, 10.16), (46.26, 10.00), (46.36, 9.92), (46.34, 9.72), (46.28, 9.68), (46.30, 9.47), (46.52, 9.42),
    (46.52, 9.24), (46.23, 9.32), (46.09, 9.18), (45.99, 9.11), (45.82, 9.08), (45.80, 8.97), (45.91, 8.87),
    (45.97, 8.75), (46.09, 8.70), (46.13, 8.62), (46.27, 8.47), (46.47, 8.49), (46.45, 8.30), (46.26, 8.13),
    (46.13, 8.17), (45.96, 8.03), (45.89, 7.87), (45.88, 7.55), (45.84, 7.06), (45.99, 6.83), (46.11, 6.76),
    (46.40, 6.79), (46.46, 6.55), (46.42, 6.33), (46.35, 6.23), (46.30, 6.25), (46.26, 6.32), (46.20, 6.34),
    (46.12, 6.11),
)  # fmt: skip

_NET_CONFIRMED = "The amounts are net: with 8.1% added they equal the operator's published price."

VAT_READINGS: dict[str, Reading] = {
    "073": Reading(
        Tax.GROSS,
        'The amounts include VAT although `tax_included` is "NO": the names of the tariffs state the same'
        ' amounts as prices for paying on the spot, for example "QR 40 Rp./kWh + 0.5 CHF".',
    ),
    "ELC": Reading(Tax.NET, _NET_CONFIRMED + " (https://intercom.help/go-electra/fr/articles/7987274)"),
}
"""Operators, by party, whose amounts are not read as `tax_included` says, with the reason."""

_UNKNOWN_TARIFF = RawTariff("", (PriceComponent(ComponentKind.ENERGY, None),), use=TariffUse.AD_HOC)
"""Makes the price of a point unknown, whatever other tariffs it has."""


class _Skip(Exception):
    """The point cannot be used, for the reason given."""


@dataclass(frozen=True)
class _Tariff:
    tariff: RawTariff
    updated: datetime | None


type _Key = tuple[str, str, str]
"""Country code, party and ID. The ID alone is unique only within a party."""


def download_files(directory: Path) -> tuple[list[Path], list[Path]]:
    """Downloads all pages, one after the other, and returns their paths: locations, tariffs."""
    return _download_pages("locations", directory), _download_pages("tariffs", directory)


def _download_pages(module: str, directory: Path) -> list[Path]:
    """Requests pages until one is empty, because a page can hold fewer objects than asked for."""
    pages: list[Path] = []
    offset = 0
    for number in range(_MAX_PAGES):
        path = directory / f"{module}-{number:03d}.json"
        download(f"{BASE_URL}/{module}?limit={PAGE_SIZE}&offset={offset}", path)
        count = len(_page(path))
        if not count:
            return pages
        pages.append(path)
        offset += count
    raise ValueError(f"More than {_MAX_PAGES} pages: {module}")


def read_points(locations: Sequence[Path], tariffs: Sequence[Path], problems: Counter[str]) -> Iterator[ChargingPoint]:
    """All usable charging points, those of Tesla included.

    Points that are left out and tariffs that cannot be used are counted in `problems` by reason.
    """
    by_key = _tariffs((entry for path in tariffs for entry in _page(path)), problems)
    points: list[ChargingPoint] = []
    newest: dict[str, tuple[datetime, int]] = {}
    for location in _locations(locations, problems):
        for evse in _evses(location, problems):
            try:
                point = _point(location, evse, by_key, problems)
            except _Skip as reason:
                problems[str(reason)] += 1
                continue
            if point.matching_id is not None:
                changed = _moment(evse.get("last_updated")) or datetime.min.replace(tzinfo=UTC)
                previous = newest.get(point.matching_id)
                if previous is not None:
                    problems["point: EVSE ID occurs twice"] += 1
                if previous is None or changed > previous[0]:
                    newest[point.matching_id] = changed, len(points)
            points.append(point)
    for index, point in enumerate(points):
        if point.matching_id is None or newest[point.matching_id][1] == index:
            yield point


def _page(path: Path) -> list[Any]:
    with path.open("rb") as file:
        response = json.load(file, parse_float=Decimal)
    entries = response.get("data") if isinstance(response, dict) else None
    if not isinstance(entries, list):
        raise ValueError(f"No list of data: {path.name}")
    return entries


def _locations(paths: Iterable[Path], problems: Counter[str]) -> Iterator[Any]:
    """Each location once: the list can change while its pages are read."""
    seen: set[_Key] = set()
    for path in paths:
        for location in _page(path):
            if isinstance(location, dict):
                key = tuple(str(location.get(k)) for k in ("country_code", "party_id", "id"))
                if key in seen:
                    problems["location: listed twice"] += 1
                    continue
                seen.add(key)
            yield location


def _evses(location: Any, problems: Counter[str]) -> list[Any]:
    evses = (location.get("evses") or []) if isinstance(location, dict) else None
    if isinstance(evses, list):
        return evses
    problems["location: unreadable"] += 1
    return []


def _point(
    location: Mapping[str, Any], evse: Any, tariffs: Mapping[_Key, _Tariff], problems: Counter[str]
) -> ChargingPoint:
    if not isinstance(evse, dict):
        raise _Skip("point: unreadable")
    if location.get("publish") is not True:
        raise _Skip("point: not for publication")
    if evse.get("status") in _NOT_IN_USE:
        raise _Skip("point: removed or planned")
    country_code, party, location_id = (_text(location.get(k)) for k in ("country_code", "party_id", "id"))
    uid = _text(evse.get("uid"))
    if country_code is None or party is None or location_id is None or uid is None:
        raise _Skip("point: no ID")
    latitude, longitude = _position(location.get("coordinates"))
    country = _country_at(latitude, longitude)
    if country is None:
        raise _Skip("point: position not in Switzerland or Liechtenstein")
    connectors = [c for c in evse.get("connectors") or [] if isinstance(c, dict)]
    power, current = _power_and_current(connectors)
    used, updated = _tariffs_of(connectors, (country_code, party), tariffs, problems)
    # The live status of a point is at status/{country_code}/{party_id}/{location_id}/evses/{uid}.
    parts = (country_code, party, location_id, uid)
    return ChargingPoint(
        source=SOURCE,
        country=country,
        time_zone=_TIME_ZONES[country],
        latitude=latitude,
        longitude=longitude,
        point_id=None if any("/" in part for part in parts) else "/".join(parts),
        evse_id=_text(evse.get("evse_id")),
        operator=_text((location.get("operator") or {}).get("name")),
        party=f"{country_code}*{party}",
        site_name=_text(location.get("name")),
        power_kw=power,
        current=current,
        updated=updated or _moment(evse.get("last_updated")),
        tariffs=used,
    )


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _position(coordinates: Any) -> tuple[float, float]:
    try:
        latitude, longitude = float(coordinates["latitude"]), float(coordinates["longitude"])
    except (KeyError, TypeError, ValueError) as error:
        raise _Skip("point: unreadable position") from error
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        raise _Skip("point: unreadable position")
    return latitude, longitude


def _country_at(latitude: float, longitude: float) -> str | None:
    """The `country` of a location is not used, because it is wrong for some."""
    if _is_inside(latitude, longitude, _LIECHTENSTEIN):
        return "LI"
    return "CH" if _is_inside(latitude, longitude, _SWITZERLAND) else None


def _is_inside(latitude: float, longitude: float, outline: Sequence[tuple[float, float]]) -> bool:
    """Whether a line from the position to the east crosses the outline an odd number of times."""
    inside = False
    for (lat1, lon1), (lat2, lon2) in pairwise((*outline, outline[0])):
        if (lat1 > latitude) != (lat2 > latitude):
            inside ^= longitude < lon1 + (lon2 - lon1) * (latitude - lat1) / (lat2 - lat1)
    return inside


def _power_and_current(connectors: Iterable[Mapping[str, Any]]) -> tuple[float | None, Current | None]:
    """Those of the strongest connector, because only one connector of a point can be used at a time."""
    options = [(_power(c), _current(c.get("power_type"))) for c in connectors]
    return max(options, key=lambda option: option[0] or 0, default=(None, None))


def _power(connector: Mapping[str, Any]) -> float | None:
    """In kW. OCPI states the maximum in watts, and omits it if it follows from voltage and current."""
    volts, amperes = ocpi.number(connector.get("max_voltage")), ocpi.number(connector.get("max_amperage"))
    calculated = None
    if volts is not None and amperes is not None:
        phases = {"AC_2_PHASE": 2, "AC_2_PHASE_SPLIT": 2, "AC_3_PHASE": 3}.get(str(connector.get("power_type")), 1)
        # The voltage is meant between phase and neutral. Some operators state the one between two phases.
        factor = math.sqrt(phases) if phases == 3 and volts >= 380 else phases
        calculated = float(volts * amperes) * factor
    stated = ocpi.number(connector.get("max_electric_power"))
    for watts in (stated, calculated):
        if watts is not None and _PLAUSIBLE_KW[0] <= float(watts) / 1000 <= _PLAUSIBLE_KW[1]:
            return float(watts) / 1000
    return None


def _current(power_type: Any) -> Current | None:
    text = str(power_type)
    return Current.DC if text == "DC" else Current.AC if text.startswith("AC_") else None


def _tariffs_of(
    connectors: Iterable[Mapping[str, Any]],
    owner: tuple[str, str],
    tariffs: Mapping[_Key, _Tariff],
    problems: Counter[str],
) -> tuple[tuple[RawTariff, ...], datetime | None]:
    """The tariffs of a point, and when the newest of those that decide its price was changed.

    The price is unknown if the connectors differ in their tariffs, because it would be shown for
    the wrong one as well, and if a tariff is missing, because it could be the one for ad-hoc payment.
    """
    by_connector: list[dict[RawTariff, _Tariff]] = []
    for connector in connectors:
        found: dict[RawTariff, _Tariff] = {}
        for tariff_id in connector.get("tariff_ids") or []:
            tariff = tariffs.get((*owner, str(tariff_id)))
            if tariff is None:
                problems["tariff: ID not in the list"] += 1
                tariff = _Tariff(_UNKNOWN_TARIFF, None)
            found[tariff.tariff] = tariff
        by_connector.append(found)
    if not by_connector:
        return (), None
    first = by_connector[0]
    if any(found.keys() != first.keys() for found in by_connector):
        problems["tariff: differs between the connectors of a point"] += 1
        return (_UNKNOWN_TARIFF,), None
    for use in (TariffUse.AD_HOC, TariffUse.UNSTATED, TariffUse.REGULAR, TariffUse.OTHER):
        times = [t.updated for t in first.values() if t.tariff.use is use and t.updated is not None]
        if times:
            return tuple(first), max(times)
    return tuple(first), None


def _tariffs(entries: Iterable[Any], problems: Counter[str]) -> dict[_Key, _Tariff]:
    result: dict[_Key, _Tariff] = {}
    for raw in entries:
        try:
            key = str(raw["country_code"]), str(raw["party_id"]), str(raw["id"])
        except (KeyError, TypeError):
            problems["tariff: no ID"] += 1
            continue
        try:
            result[key] = _tariff(raw)
        except (AttributeError, KeyError, TypeError, ValueError):
            problems["tariff: unreadable"] += 1
            result[key] = _Tariff(_UNKNOWN_TARIFF, None)
    return result


def _tariff(raw: Mapping[str, Any]) -> _Tariff:
    reading = VAT_READINGS.get(raw.get("party_id"))
    elements = [e for e in raw["elements"] if not ocpi.is_reservation(ocpi.restrictions_of(e))]
    prices = [price for element in elements for price in element["price_components"]]
    components = [
        _component(price, ocpi.conditions(ocpi.restrictions_of(element)), _tax(raw, price, reading))
        for element in elements
        for price in element["price_components"]
    ]
    minimum = raw.get("min_price")
    if minimum is not None:
        amounts = {"excl_vat": minimum.get("before_taxes"), "incl_vat": minimum.get("after_taxes")}
        components.append(ocpi.minimum_price(amounts, gross_must_exceed_net=False))
    tariff = RawTariff(
        currency=str(raw.get("currency") or ""),
        components=tuple(c for c in components if c is not None),
        use=ocpi.tariff_use(raw.get("type")),
        valid_from=_limit(raw.get("start_date_time")),
        valid_until=_limit(raw.get("end_date_time")),
        unsupported=frozenset(term for price in prices for term in _unsupported(price)),
    )
    return _Tariff(tariff, _moment(raw.get("last_updated")))


def _tax(raw: Mapping[str, Any], price: Mapping[str, Any], reading: Reading | None) -> Tax:
    """OCPI 2.3 states in `tax_included` whether the amounts of a tariff include VAT.

    `N/A` means that no tax applies, so the amount is what is paid. With a VAT rate beside an amount
    this contradicts itself.
    """
    if reading is not None:
        return reading.tax
    included = raw.get("tax_included")
    if included == "YES":
        return Tax.GROSS
    if included == "NO":
        return Tax.NET
    if included == "N/A" and not ocpi.number(price.get("vat")):
        return Tax.GROSS
    return Tax.UNSTATED


def _limit(text: Any) -> datetime | None:
    moment = ocpi.moment(text, naive_is_utc=True)
    if text and moment is None:
        raise ValueError(f"Unreadable validity: {text}")
    return moment


def _moment(text: Any) -> datetime | None:
    """In OCPI a time without time zone is in UTC."""
    return ocpi.changed(text, naive_is_utc=True)


def _component(raw: Mapping[str, Any], conditions: Conditions, tax: Tax) -> PriceComponent | None:
    """None if the kind is unknown, which `_unsupported` reports."""
    kind = ocpi.KINDS.get(raw["type"])
    if kind is None:
        return None
    return ocpi.component(kind, raw, conditions, read_step=ocpi.step_if_readable, tax=tax)


def _unsupported(price: Mapping[str, Any]) -> list[str]:
    if price["type"] not in ocpi.KINDS:
        return [str(price["type"])]
    if price["type"] == "ENERGY" and ocpi.is_large_energy_step(ocpi.number(price.get("step_size"))):
        return ["step_size of ENERGY"]
    return []
