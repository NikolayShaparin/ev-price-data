"""The Netherlands: DOT-NL, the national access point for charging points, operated by NDW.

Two compressed JSON files with the locations and tariffs of all operators, following OCPI 2.2.1.
"""

import gzip
import json
import math
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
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

SOURCE = "ndw"
LOCATIONS_URL = "https://opendata.ndw.nu/charging_point_locations_ocpi.json.gz"
TARIFFS_URL = "https://opendata.ndw.nu/charging_point_tariffs_ocpi.json.gz"

_PLAUSIBLE_KW = (1, 2000)
_NOT_IN_USE = {"REMOVED", "PLANNED"}

# Latitude and longitude of the corners of an area that contains the European part of the country.
# On land it reaches a few kilometres beyond the border, so that no Dutch point is lost.
_OUTLINE = (
    (51.42, 3.32), (51.28, 3.33), (51.21, 3.38), (51.21, 3.62), (51.17, 3.78), (51.17, 3.92), (51.20, 4.05),
    (51.23, 4.13), (51.34, 4.21), (51.34, 4.43), (51.43, 4.43), (51.43, 4.52), (51.39, 4.66), (51.46, 4.77),
    (51.46, 4.80), (51.39, 4.82), (51.37, 4.93), (51.37, 5.03), (51.29, 5.06), (51.22, 5.21), (51.23, 5.48),
    (51.18, 5.54), (51.12, 5.79), (50.96, 5.69), (50.84, 5.62), (50.78, 5.65), (50.72, 5.67), (50.72, 6.03),
    (50.78, 6.06), (50.84, 6.11), (50.92, 6.13), (50.95, 6.05), (50.99, 5.95), (51.03, 5.99), (51.13, 6.20),
    (51.22, 6.12), (51.33, 6.26), (51.47, 6.27), (51.61, 6.16), (51.66, 6.16), (51.75, 6.01), (51.79, 6.01),
    (51.84, 6.15), (51.84, 6.30), (51.81, 6.40), (51.83, 6.55), (51.87, 6.76), (51.97, 6.87), (52.03, 6.78),
    (52.13, 6.90), (52.21, 7.08), (52.37, 7.11), (52.46, 7.02), (52.47, 6.76), (52.60, 6.76), (52.61, 7.02),
    (52.63, 7.10), (52.81, 7.12), (52.99, 7.25), (53.33, 7.25), (53.50, 6.75), (53.60, 6.50), (53.60, 4.60),
    (51.70, 3.20),
)  # fmt: skip

_NOT_CONFIRMED = "Neither a price including VAT nor one without VAT is confirmed by a published price of the operator."

VAT_READINGS: dict[str, Reading] = {
    "LNT": Reading(
        Tax.GROSS,
        "The amounts include VAT, although 21% is stated beside them: they are net list prices plus 21%"
        " (0.4235 = 0.35 * 1.21), and amusement parks charge exactly these amounts.",
    ),
    "BPE": Reading(Tax.UNSTATED, _NOT_CONFIRMED + " The tariff is probably outdated."),
    "CKE": Reading(Tax.UNSTATED, _NOT_CONFIRMED + " The tariffs are probably outdated."),
    "PFG": Reading(Tax.UNSTATED, _NOT_CONFIRMED),
    "LEV": Reading(Tax.UNSTATED, _NOT_CONFIRMED),
}
"""Operators, by party, whose amounts are not read as OCPI defines them, with the reason.
`UNSTATED` makes their prices unknown."""
_END_DATE_INCLUDED = {"NUO"}
"""Operators, by party, whose `end_date` is the last day with the price. OCPI defines it as the first day without it.
Vattenfall InCharge states whole quarters, such as 2026-07-01 to 2026-09-30, and one period from 2025-10-03 to
2025-10-03."""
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


def download_files(directory: Path) -> tuple[Path, Path]:
    """Downloads both files, one after the other, and returns their paths: locations, tariffs."""
    locations, tariffs = directory / "locations.json.gz", directory / "tariffs.json.gz"
    download(LOCATIONS_URL, locations)
    download(TARIFFS_URL, tariffs)
    return locations, tariffs


def read_points(locations: Path, tariffs: Path, problems: Counter[str]) -> Iterator[ChargingPoint]:
    """All usable charging points, those of Tesla included.

    Points that are left out and tariffs that cannot be used are counted in `problems` by reason.
    """
    by_key = _tariffs(_entries(tariffs), problems)
    points: list[ChargingPoint] = []
    newest: dict[str, tuple[datetime, int]] = {}
    for location in _entries(locations):
        for evse in _evses(location, problems):
            try:
                point = _point(location, evse, by_key, problems)
            except _Skip as reason:
                problems[str(reason)] += 1
                continue
            if point.matching_id is not None:
                # Some points are listed twice, often because an old entry was not removed.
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


def _entries(path: Path) -> list[Any]:
    with gzip.open(path, "rb") as file:
        entries = json.load(file, parse_float=Decimal)
    if not isinstance(entries, list):
        raise ValueError(f"Not a list: {path.name}")
    return entries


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
    # OCPI allows such a location to be shown only to the parties it names.
    if location.get("publish") is not True:
        raise _Skip("point: not for publication")
    if evse.get("status") in _NOT_IN_USE:
        raise _Skip("point: removed or planned")
    country_code, party, location_id = (_text(location.get(k)) for k in ("country_code", "party_id", "id"))
    if country_code is None or party is None or location_id is None:
        raise _Skip("point: no ID")
    latitude, longitude = _position(location.get("coordinates"))
    if not _is_in_the_netherlands(latitude, longitude):
        raise _Skip("point: position not in the Netherlands")
    connectors = [c for c in evse.get("connectors") or [] if isinstance(c, dict)]
    power, current = _power_and_current(connectors)
    used, updated = _tariffs_of(connectors, (country_code, party), tariffs, problems)
    return ChargingPoint(
        source=SOURCE,
        country="NL",
        time_zone="Europe/Amsterdam",
        latitude=latitude,
        longitude=longitude,
        # The live status knows only locations, each with the number of its free points.
        point_id=f"{country_code}-{party}-{location_id}",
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
        return float(coordinates["latitude"]), float(coordinates["longitude"])
    except (KeyError, TypeError, ValueError) as error:
        raise _Skip("point: unreadable position") from error


def _is_in_the_netherlands(latitude: float, longitude: float) -> bool:
    """Whether a line from the position to the east crosses the outline an odd number of times."""
    inside = False
    for (lat1, lon1), (lat2, lon2) in pairwise((*_OUTLINE, _OUTLINE[0])):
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
                problems["tariff: ID not in the file"] += 1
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
    elements = [e for e in raw["elements"] if not ocpi.is_reservation(ocpi.restrictions_of(e))]
    prices = [price for element in elements for price in element["price_components"]]
    components = [
        _component(price, _conditions(element, raw.get("party_id")), VAT_READINGS.get(raw.get("party_id")))
        for element in elements
        for price in element["price_components"]
    ]
    if raw.get("min_price") is not None:
        components.append(ocpi.minimum_price(raw["min_price"], gross_must_exceed_net=False))
    unsupported = {term for price in prices for term in _unsupported(price)}
    if raw.get("party_id") == "EFL" and _has_dated_and_undated_energy(elements):
        # Day-ahead tariffs publish hourly prices for one or two days plus an undated fallback;
        # publishing the fallback once the dated prices end could be wrong.
        unsupported.add("day-ahead price")
    tariff = RawTariff(
        currency=str(raw.get("currency") or ""),
        components=tuple(c for c in components if c is not None),
        use=ocpi.tariff_use(raw.get("type")),
        valid_from=_limit(raw.get("start_date_time")),
        valid_until=_limit(raw.get("end_date_time")),
        unsupported=frozenset(unsupported),
    )
    return _Tariff(tariff, _moment(raw.get("last_updated")))


def _conditions(element: Mapping[str, Any], party: Any) -> Conditions:
    result = ocpi.conditions(ocpi.restrictions_of(element))
    if party in _END_DATE_INCLUDED and result.valid_until is not None and result.valid_until < date.max:
        return replace(result, valid_until=result.valid_until + timedelta(days=1))
    return result


def _has_dated_and_undated_energy(elements: Iterable[Mapping[str, Any]]) -> bool:
    """Whether a tariff mixes dated energy prices with an undated fallback, as E-Flux does for day-ahead tariffs."""
    has_dated = has_undated = False
    for element in elements:
        if not any(price.get("type") == "ENERGY" for price in element["price_components"]):
            continue
        restrictions = ocpi.restrictions_of(element)
        has_start, has_end = bool(restrictions.get("start_date")), bool(restrictions.get("end_date"))
        has_dated |= has_start and has_end
        has_undated |= not has_start and not has_end
    return has_dated and has_undated


def _limit(text: Any) -> datetime | None:
    moment = ocpi.moment(text, naive_is_utc=True)
    if text and moment is None:
        raise ValueError(f"Unreadable validity: {text}")
    return moment


def _moment(text: Any) -> datetime | None:
    """In OCPI a time without time zone is in UTC."""
    return ocpi.changed(text, naive_is_utc=True)


def _component(raw: Mapping[str, Any], conditions: Conditions, reading: Reading | None) -> PriceComponent | None:
    """None if the kind is unknown, which `_unsupported` reports.

    OCPI 2.2.1 defines all prices as net, with the VAT rate beside them. Operators that omit the
    rate do not follow this reliably, so without it a price counts as unstated.
    """
    kind = ocpi.KINDS.get(raw["type"])
    if kind is None:
        return None
    if reading is not None:
        tax = reading.tax
    else:
        tax = Tax.NET if raw.get("vat") is not None else Tax.UNSTATED
    return ocpi.component(kind, raw, conditions, read_step=ocpi.step_if_readable, tax=tax)


def _unsupported(price: Mapping[str, Any]) -> list[str]:
    if price["type"] not in ocpi.KINDS:
        return [str(price["type"])]
    if price["type"] == "ENERGY" and ocpi.is_large_energy_step(ocpi.number(price.get("step_size"))):
        return ["step_size of ENERGY"]
    return []
