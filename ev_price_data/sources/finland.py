"""Finland: the national access point for charging points, operated by Fintraffic.

Two JSON files with the locations and tariffs of all operators. The fields are those of OCPI, but
written like `priceComponents` in place of `price_components`, and the locations are GeoJSON.
"""

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .. import ocpi
from ..download import download
from ..model import ChargingPoint, ComponentKind, Current, PriceComponent, RawTariff, TariffUse, Tax

SOURCE = "fintraffic"
PAGE_URL = "https://www.digitraffic.fi/en/road-traffic/afir/"
LOCATIONS_URL = "https://afir.digitraffic.fi/api/charging-network/v1/locations/all"
TARIFFS_URL = "https://afir.digitraffic.fi/api/charging-network/v1/tariffs/all"

UNMARKED_TARIFFS_IN_USE: dict[str, str] = {}
"""Operators, by party such as `FI*ABC`, whose tariffs without a type apply without a contract, with the evidence.

About half of the tariffs have no type. By the definition of OCPI they are valid for all sessions, but
here they can as well be prices for customers, so those of all other operators are not used."""

APP_ONLY: dict[str, str] = {
    "NO*AIM": (
        "Aimo Charge says that charging takes its app and that only the app shows the prices"
        " (https://www.aimopark.fi/en/aimo-charge/, read 2026-12-31)."
    ),
}
"""Operators, by party, whose tariffs are not used although they are marked for ad-hoc payment, with the reason."""

PRICE_OF_THE_MOMENT: dict[str, str] = {
    "FI*NES": (
        "Neste states its tariffs anew every hour, without the times at which they apply. On 2026-12-31, 18 of 52"
        " stations had 0.31 in the evening in place of 0.33 to 0.39, and 2 others had become 0.03 and 0.04 dearer."
    ),
}
"""Operators, by party, whose tariffs apply only at the moment of the download, with the evidence.
They are not used, because a night price would be published for the whole next day."""

ONE_PRICE_PER_CURRENT: dict[str, str] = {
    "FI*LDL": (
        "Lidl has one tariff for AC and one for DC. At 4 of its sites, 3 DC points have the one for AC and 5 AC"
        " points the one for DC (2026-12-31)."
    ),
}
"""Operators, by party, with one tariff for AC and another one for DC, with the evidence.
A point with the tariff that most points of the other current have is probably mixed up, so its price is unknown."""

_PLAUSIBLE_KW = (1, 2000)
# The source has only chargers in Finland, so a rough area is enough to find wrong positions.
_LATITUDES = (59.5, 70.2)
_LONGITUDES = (19.0, 31.7)
_TAXES = {"YES": Tax.GROSS, "NO": Tax.NET}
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
    locations, tariffs = directory / "locations.json", directory / "tariffs.json"
    # The server refuses requests without gzip.
    download(LOCATIONS_URL, locations, compressed=True)
    download(TARIFFS_URL, tariffs, compressed=True)
    return locations, tariffs


def data_time(locations: Path, tariffs: Path) -> datetime:
    """The time that the files state for their data, the older one of the two."""
    times = [_moment(_read(path).get("modifiedAt")) for path in (locations, tariffs)]
    if None in times:
        raise ValueError("Missing or unreadable modifiedAt")
    return min(time for time in times if time is not None)


def read_points(locations: Path, tariffs: Path, problems: Counter[str]) -> Iterator[ChargingPoint]:
    """All usable charging points, those of Tesla included.

    Points that are left out and tariffs that cannot be used are counted in `problems` by reason.
    """
    by_key = _tariffs(_entries(tariffs, "tariffs"), problems)
    points: list[ChargingPoint] = []
    newest: dict[str, tuple[datetime, int]] = {}
    for feature in _entries(locations, "features"):
        for evse in _evses(feature, problems):
            try:
                point = _point(feature, evse, by_key, problems)
            except _Skip as reason:
                problems[str(reason)] += 1
                continue
            if point.matching_id is not None:
                changed = _moment(evse.get("modifiedAt")) or datetime.min.replace(tzinfo=UTC)
                previous = newest.get(point.matching_id)
                if previous is not None:
                    problems["point: EVSE ID occurs twice"] += 1
                if previous is None or changed > previous[0]:
                    newest[point.matching_id] = changed, len(points)
            points.append(point)
    kept = [p for i, p in enumerate(points) if p.matching_id is None or newest[p.matching_id][1] == i]
    yield from _without_mixed_up_tariffs(kept, problems)


def _without_mixed_up_tariffs(points: Iterable[ChargingPoint], problems: Counter[str]) -> Iterator[ChargingPoint]:
    """The points, without tariffs where an operator in `ONE_PRICE_PER_CURRENT` has those of AC and DC mixed up."""
    points = list(points)
    counts: dict[tuple[str | None, Current | None], Counter[tuple[RawTariff, ...]]] = defaultdict(Counter)
    for point in points:
        if point.party in ONE_PRICE_PER_CURRENT and point.tariffs:
            counts[point.party, point.current][point.tariffs] += 1
    usual = {key: found.most_common(1)[0][0] for key, found in counts.items()}
    for point in points:
        other = {Current.AC: Current.DC, Current.DC: Current.AC}.get(point.current)
        if point.tariffs and point.tariffs == usual.get((point.party, other)) != usual[point.party, point.current]:
            problems["tariff: that of the other current"] += 1
            point = replace(point, tariffs=(_UNKNOWN_TARIFF,))
        yield point


def _read(path: Path) -> dict[str, Any]:
    with path.open("rb") as file:
        content = json.load(file, parse_float=Decimal)
    if not isinstance(content, dict):
        raise ValueError(f"Not an object: {path.name}")
    return content


def _entries(path: Path, name: str) -> list[Any]:
    entries = _read(path).get(name)
    if not isinstance(entries, list):
        raise ValueError(f"No list of {name}: {path.name}")
    return entries


def _evses(feature: Any, problems: Counter[str]) -> list[Any]:
    properties = feature.get("properties") if isinstance(feature, dict) else None
    evses = (properties.get("evses") or []) if isinstance(properties, dict) else None
    if isinstance(evses, list):
        return evses
    problems["location: unreadable"] += 1
    return []


def _point(
    feature: Mapping[str, Any], evse: Any, tariffs: Mapping[_Key, _Tariff], problems: Counter[str]
) -> ChargingPoint:
    if not isinstance(evse, dict):
        raise _Skip("point: unreadable")
    location = feature["properties"]
    operator = location.get("operator")
    if not isinstance(operator, dict):
        raise _Skip("point: no operator")
    country_code, party = _text(operator.get("countryCode")), _text(operator.get("partyId"))
    if country_code is None or party is None:
        raise _Skip("point: no operator")
    latitude, longitude = _position(feature.get("geometry"))
    connectors = [c for c in evse.get("connectors") or [] if isinstance(c, dict)]
    power, current = _power_and_current(connectors)
    used, updated = _tariffs_of(connectors, (country_code, party), tariffs, problems)
    return ChargingPoint(
        source=SOURCE,
        country="FI",
        time_zone="Europe/Helsinki",
        latitude=latitude,
        longitude=longitude,
        # No `point_id`, as it is only for the live status, which is not requested for this source.
        evse_id=_text(evse.get("id")),
        operator=_text((operator.get("details") or {}).get("name")),
        party=f"{country_code}*{party}",
        site_name=_text(location.get("name")),
        power_kw=power,
        current=current,
        updated=updated or _moment(evse.get("modifiedAt")),
        tariffs=used,
    )


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _position(geometry: Any) -> tuple[float, float]:
    """Latitude and longitude. GeoJSON states the longitude first."""
    try:
        longitude, latitude = (float(value) for value in geometry["coordinates"][:2])
    except (KeyError, TypeError, ValueError) as error:
        raise _Skip("point: unreadable position") from error
    if not (_LATITUDES[0] <= latitude <= _LATITUDES[1] and _LONGITUDES[0] <= longitude <= _LONGITUDES[1]):
        raise _Skip("point: position not in Finland")
    return latitude, longitude


def _power_and_current(connectors: Iterable[Mapping[str, Any]]) -> tuple[float | None, Current | None]:
    """Those of the strongest connector, because only one connector of a point can be used at a time."""
    options = [(_power(c.get("maxElectricPower")), _current(c.get("powerType"))) for c in connectors]
    return max(options, key=lambda option: option[0] or 0, default=(None, None))


def _power(watts: Any) -> float | None:
    """In kW."""
    stated = ocpi.number(watts)
    if stated is None or not _PLAUSIBLE_KW[0] <= stated / 1000 <= _PLAUSIBLE_KW[1]:
        return None
    return float(stated) / 1000


def _current(power_type: Any) -> Current | None:
    text = str(power_type)
    return Current.DC if text == "DC" else Current.AC if text.startswith("AC_") else None


def _tariffs_of(
    connectors: Iterable[Mapping[str, Any]],
    owner: tuple[str, str],
    tariffs: Mapping[_Key, _Tariff],
    problems: Counter[str],
) -> tuple[tuple[RawTariff, ...], datetime | None]:
    """The tariffs of a point that can be used, and when the newest ad-hoc one was changed.

    A tariff that is not published counts like one without a type: it has no mark for ad-hoc payment.
    The price is unknown if the connectors differ in their tariffs, because it would be shown for the
    wrong one as well.
    """
    by_connector: list[dict[RawTariff, _Tariff]] = []
    for connector in connectors:
        found: dict[RawTariff, _Tariff] = {}
        for tariff_id in connector.get("tariffIds") or []:
            tariff = tariffs.get((*owner, str(tariff_id)))
            if tariff is None:
                problems["tariff: ID not in the file"] += 1
            elif "*".join(owner) in APP_ONLY:
                problems["tariff: of an operator whose prices are only for its app"] += 1
            elif "*".join(owner) in PRICE_OF_THE_MOMENT:
                problems["tariff: applies only at the moment of the download"] += 1
            elif tariff.tariff.use is TariffUse.UNSTATED and "*".join(owner) not in UNMARKED_TARIFFS_IN_USE:
                problems["tariff: not marked for ad-hoc payment"] += 1
            else:
                found[tariff.tariff] = tariff
        by_connector.append(found)
    if not by_connector:
        return (), None
    first = by_connector[0]
    if any(found.keys() != first.keys() for found in by_connector):
        problems["tariff: differs between the connectors of a point"] += 1
        return (_UNKNOWN_TARIFF,), None
    times = [
        t.updated for t in first.values() if t.updated and t.tariff.use in (TariffUse.AD_HOC, TariffUse.UNSTATED)
    ]
    return tuple(first), max(times, default=None)


def _tariffs(entries: Iterable[Any], problems: Counter[str]) -> dict[_Key, _Tariff]:
    result: dict[_Key, _Tariff] = {}
    for raw in entries:
        try:
            key = str(raw["countryCode"]), str(raw["partyId"]), str(raw["id"])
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
    elements = [_as_in_ocpi(element) for element in raw["elements"]]
    elements = [e for e in elements if not ocpi.is_reservation(ocpi.restrictions_of(e))]
    components = [
        ocpi.component(ocpi.KINDS[price["type"]], price, conditions, read_step=ocpi.step_if_readable)
        for element in elements
        for conditions in (ocpi.conditions(ocpi.restrictions_of(element)),)
        for price in element["price_components"]
        if price["type"] in ocpi.KINDS
    ]
    if (minimum := raw.get("minPrice")) is not None:
        amounts = {"excl_vat": minimum.get("beforeTaxes"), "incl_vat": minimum.get("afterTaxes")}
        components.append(ocpi.minimum_price(amounts, gross_must_exceed_net=True))
    unsupported = {term for element in elements for price in element["price_components"] for term in _unsupported(price)}
    tariff = RawTariff(
        currency=str(raw.get("currency") or ""),
        components=tuple(components),
        tax=_TAXES.get(str(raw.get("taxIncluded")), Tax.UNSTATED),
        use=ocpi.tariff_use(raw.get("type")),
        valid_from=_limit(raw.get("startDateTime")),
        valid_until=_limit(raw.get("endDateTime")),
        unsupported=frozenset(unsupported),
    )
    return _Tariff(tariff, _moment(raw.get("lastUpdated")))


def _as_in_ocpi(value: Any) -> Any:
    """The same content with the names of its fields as OCPI writes them: `stepSize` becomes `step_size`."""
    if isinstance(value, dict):
        return {re.sub("[A-Z]", lambda c: f"_{c[0].lower()}", name): _as_in_ocpi(v) for name, v in value.items()}
    return [_as_in_ocpi(v) for v in value] if isinstance(value, list) else value


def _limit(text: Any) -> datetime | None:
    moment = ocpi.moment(text, naive_is_utc=True)
    if text and moment is None:
        raise ValueError(f"Unreadable validity: {text}")
    return moment


def _moment(text: Any) -> datetime | None:
    return ocpi.changed(text, naive_is_utc=True)


def _unsupported(price: Mapping[str, Any]) -> list[str]:
    if price["type"] not in ocpi.KINDS:
        return [str(price["type"])]
    if price["type"] == "ENERGY" and ocpi.is_large_energy_step(ocpi.number(price.get("step_size"))):
        return ["step_size of ENERGY"]
    return []
