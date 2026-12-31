"""Ireland: the national access point for charging points, operated by Transport Infrastructure Ireland (TII).

Two JSON files with the OCPI locations and tariffs of all operators, grouped by operator under `cpo`.
"""

import json
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .. import ocpi
from ..download import download
from ..model import ChargingPoint, Current, RawTariff, Tax
from ..operators import Operator, tariffs_of_listed_operator

SOURCE = "tii"
PAGE_URL = "https://data.gov.ie/dataset/dxp-ocpi-api-service-ev-charging-infrastructure-data"
LOCATIONS_URL = "https://dxp.tii.ie/ocpi/static"
TARIFFS_URL = "https://dxp.tii.ie/ocpi/tariffs"

_CHECKED = date(2026, 12, 31)

OPERATORS: dict[str, Operator] = {
    "IE*ESB": Operator(
        _CHECKED,
        "With 9% added, equal to its rates for contactless payment"
        " (https://esb.ie/what-we-do/ecars/price-plans).",
        {Current.AC: {0: Decimal("0.72")}, Current.DC: {0: Decimal("0.85")}},
    ),
    "IE*LDL": Operator(
        _CHECKED,
        "With 9% added, equal to its published prices"
        " (https://www.lidl.ie/c/electric-vehicle-charging-points/s10020571).",
        {Current.AC: {0: Decimal("0.61")}, Current.DC: {0: Decimal("0.63")}},
    ),
    "IE*IOY": Operator(
        _CHECKED,
        "With 9% added, equal to the price for paying directly at one site, and 0.85 EUR at six others; the page"
        " says that a station can cost more (https://www.ionity.eu/ie). The blocking fee is taxed at 23%.",
        {Current.DC: {0: Decimal("0.81")}},
        delayed_time_vat=Decimal(23),
    ),
    "IE*CKE": Operator(
        _CHECKED,
        'Its page names no price. With 9% added, the data equals the "up to 69c per kWh" of a newspaper'
        " (https://www.irishtimes.com/motors/2026/09/02/"
        "ev-public-charging-price-rises-can-i-save-money-by-shopping-around/).",
        {Current.DC: {0: Decimal("0.69")}},
    ),
}
"""Operators whose tariffs are used, by party."""

# The source has only chargers in Ireland, so a rough area is enough to find wrong positions.
_LATITUDES = (51.3, 55.5)
_LONGITUDES = (-10.8, -5.9)
_TAXES = {None: Tax.UNSTATED, "YES": Tax.GROSS, "NO": Tax.NET}
_LEFT_OUT = ("REMOVED", "PLANNED")
# A power that is computed from voltage and current and lies outside is not believed.
_COMPUTED_KW = (1, 1000)
# Up to this voltage, that of three phases is meant between a phase and neutral, above it between two phases.
_PHASE_VOLTS = 250


class _Skip(Exception):
    """The point cannot be used, for the reason given."""


type _Tariffs = Mapping[str, ocpi.DatedTariff | None]
"""By ID. None for an ID that occurs twice."""


def download_files(directory: Path) -> tuple[Path, Path]:
    """Downloads both files, one after the other, and returns their paths: locations, tariffs."""
    locations, tariffs = directory / "locations.json", directory / "tariffs.json"
    download(LOCATIONS_URL, locations, compressed=True)
    download(TARIFFS_URL, tariffs, compressed=True)
    return locations, tariffs


def data_time(locations: Path, tariffs: Path) -> datetime:
    """The newest change of any entry, as the files state no time of their own.

    A feed that stands still is noticed by it.
    """
    entries = list(_entries(tariffs, "tariffs", Counter()))
    for location in _entries(locations, "locations", Counter()):
        entries.append(location)
        for evse in ocpi.evses_of(location, Counter()):
            if isinstance(evse, dict):
                entries.append(evse)
                entries.extend(ocpi.connectors_of(evse))
    times = (_moment(entry.get("last_updated")) for entry in entries if isinstance(entry, dict))
    newest = max((time for time in times if time is not None), default=None)
    if newest is None:
        raise ValueError("No readable last_updated")
    return newest


def read_points(locations: Path, tariffs: Path, problems: Counter[str]) -> Iterator[ChargingPoint]:
    """All usable charging points, those of Tesla included.

    Points that are left out and tariffs that cannot be used are counted in `problems` by reason.
    """
    by_id = _tariffs(_entries(tariffs, "tariffs", problems), problems)
    entries: list[tuple[ChargingPoint, datetime | None]] = []
    # Removed only afterwards, so that an older entry of the same EVSE ID does not bring the point back.
    left_out: set[int] = set()
    for location in _entries(locations, "locations", problems):
        for evse in ocpi.evses_of(location, problems):
            try:
                point = _point(location, evse, by_id, problems)
            except _Skip as reason:
                problems[str(reason)] += 1
                continue
            if evse.get("status") in _LEFT_OUT:
                left_out.add(id(point))
            entries.append((point, _moment(evse.get("last_updated"))))
    for point in ocpi.newest_per_evse_id(entries, problems):
        if id(point) in left_out:
            problems["point: removed or planned"] += 1
        else:
            yield point


def _entries(path: Path, name: str, problems: Counter[str]) -> Iterator[Any]:
    """The entries of the list `name` of all operators."""
    with path.open("rb") as file:
        content = json.load(file, parse_float=Decimal)
    operators = content.get("cpo") if isinstance(content, dict) else None
    if not isinstance(operators, list):
        raise ValueError(f"No list of operators: {path.name}")
    for operator in operators:
        entries = operator.get(name) if isinstance(operator, dict) else None
        if isinstance(entries, list):
            yield from entries
        else:
            problems[f"operator: no list of {name}"] += 1


def _point(location: Mapping[str, Any], evse: Any, tariffs: _Tariffs, problems: Counter[str]) -> ChargingPoint:
    if not isinstance(evse, dict):
        raise _Skip("point: unreadable")
    country_code, party_id = ocpi.text(location.get("country_code")), ocpi.text(location.get("party_id"))
    if country_code is None or party_id is None:
        raise _Skip("point: no operator")
    party = f"{country_code}*{party_id}"
    latitude, longitude = _position(location.get("coordinates"))
    connectors = ocpi.connectors_of(evse)
    power, current = ocpi.strongest((_power_kw(c), ocpi.current(c.get("power_type"))) for c in connectors)
    used, updated = tariffs_of_listed_operator(
        OPERATORS,
        [[tariffs.get(str(tariff_id)) for tariff_id in c.get("tariff_ids") or []] for c in connectors],
        country="IE",
        party=party,
        power_kw=power,
        current=current,
        problems=problems,
    )
    operator = location.get("operator")
    return ChargingPoint(
        source=SOURCE,
        country="IE",
        # Not that of the file, which often names another one.
        time_zone="Europe/Dublin",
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
        raise _Skip("point: position not in Ireland")
    return latitude, longitude


def _power_kw(connector: Mapping[str, Any]) -> float | None:
    """The stated power, or else the one that follows from the highest voltage and current."""
    stated = connector.get("max_electric_power")
    if stated is not None:
        return ocpi.power_kw(stated)
    volts, amperes = ocpi.number(connector.get("max_voltage")), ocpi.number(connector.get("max_amperage"))
    if volts is None or amperes is None or volts <= 0 or amperes <= 0:
        return None
    match connector.get("power_type"):
        case "DC" | "AC_1_PHASE":
            watts = volts * amperes
        case "AC_3_PHASE":
            watts = (Decimal(3) if volts <= _PHASE_VOLTS else Decimal(3).sqrt()) * volts * amperes
        case _:
            return None
    kilowatts = watts / 1000
    return float(kilowatts) if _COMPUTED_KW[0] <= kilowatts <= _COMPUTED_KW[1] else None


def _tariffs(entries: Iterable[Any], problems: Counter[str]) -> dict[str, ocpi.DatedTariff | None]:
    result: dict[str, ocpi.DatedTariff | None] = {}
    for raw in entries:
        if not isinstance(raw, dict) or raw.get("id") is None:
            problems["tariff: no ID"] += 1
            continue
        key = str(raw["id"])
        if key in result:
            problems["tariff: ID occurs twice"] += 1
            result[key] = None
            continue
        party = f"{raw.get('country_code')}*{raw.get('party_id')}"
        try:
            result[key] = ocpi.DatedTariff(_tariff(raw), _moment(raw.get("last_updated")), party)
        except (AttributeError, KeyError, TypeError, ValueError):
            problems["tariff: unreadable"] += 1
            result[key] = ocpi.DatedTariff(ocpi.UNKNOWN_TARIFF, None, party)
    return result


def _tariff(raw: Mapping[str, Any]) -> RawTariff:
    # The lowest prices of the operators are in euros, so amounts in another currency cannot be compared.
    if raw.get("currency") != "EUR":
        raise ValueError(f"Not in euros: {raw.get('currency')}")
    elements = ocpi.without_reservations(raw["elements"])
    components = ocpi.price_components(elements)
    if (minimum := raw.get("min_price")) is not None:
        components.append(ocpi.minimum_price(minimum, gross_must_exceed_net=True))
    return RawTariff(
        currency="EUR",
        components=tuple(components),
        tax=_TAXES[raw.get("tax_included")],
        use=ocpi.tariff_use(raw.get("type")),
        valid_from=_limit(raw.get("start_date_time")),
        valid_until=_limit(raw.get("end_date_time")),
        unsupported=ocpi.unsupported_terms(elements),
    )


def _limit(text: Any) -> datetime | None:
    moment = ocpi.moment(text, naive_is_utc=True)
    if text and moment is None:
        raise ValueError(f"Unreadable validity: {text}")
    return moment


def _moment(text: Any) -> datetime | None:
    return ocpi.changed(text, naive_is_utc=True)
