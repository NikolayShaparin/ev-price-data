"""France: QualiCharge, the national register of charging points and their tariffs.

Two CSV files: one row per charging point, and one row per version of a tariff with the IDs of its
points. The tariff itself is a JSON object that follows OCPI 2.2 or 2.3.
"""

import csv
import json
import math
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from ..download import download
from ..model import (
    EVERY_DAY,
    ChargingPoint,
    ComponentKind,
    Conditions,
    Current,
    PriceComponent,
    RawTariff,
    TariffUse,
    Tax,
)

SOURCE = "qualicharge"
# These addresses stay the same when the files are replaced; they redirect to the current file.
POINTS_URL = "https://www.data.gouv.fr/api/1/datasets/r/8bb0a6e2-1016-42ba-aaee-f72f55c82e9f"
TARIFFS_URL = "https://www.data.gouv.fr/api/1/datasets/r/95b787a1-3c50-4bad-a51c-fa90ccc6661c"

# The list of points of a tariff can be longer than the standard limit for a CSV field.
_MAX_FIELD_LENGTH = 1 << 26
_PLAUSIBLE_KW = (1, 2000)
_EARLIEST = datetime.min.replace(tzinfo=UTC)


class _Area(NamedTuple):
    country: str
    time_zone: str
    south: float
    north: float
    west: float
    east: float


_AREAS = (
    _Area("FR", "Europe/Paris", 41.3, 51.2, -5.3, 9.6),
    _Area("GP", "America/Guadeloupe", 15.8, 16.6, -61.9, -60.9),
    _Area("MQ", "America/Martinique", 14.3, 15.0, -61.3, -60.7),
    _Area("GF", "America/Cayenne", 2.0, 6.0, -54.7, -51.5),
    _Area("RE", "Indian/Reunion", -21.5, -20.8, 55.1, 55.9),
    _Area("YT", "Indian/Mayotte", -13.1, -12.5, 44.9, 45.4),
    _Area("PM", "America/Miquelon", 46.7, 47.2, -56.5, -56.1),
    _Area("BL", "America/St_Barthelemy", 17.8, 18.0, -63.0, -62.7),
    _Area("MF", "America/Marigot", 18.04, 18.2, -63.2, -62.9),
    _Area("NC", "Pacific/Noumea", -23.0, -19.4, 163.4, 168.3),
    _Area("WF", "Pacific/Wallis", -14.4, -13.1, -178.3, -176.0),
    # The first area that contains the position counts, so the smaller ones come first.
    _Area("PF", "Pacific/Marquesas", -10.8, -7.7, -141.0, -138.2),
    _Area("PF", "Pacific/Gambier", -23.5, -22.8, -135.4, -134.2),
    _Area("PF", "Pacific/Tahiti", -28.0, -14.0, -155.0, -135.4),
)

_KINDS = {
    "ENERGY": ComponentKind.ENERGY,
    "FLAT": ComponentKind.START,
    "TIME": ComponentKind.CHARGING,
    "PARKING_TIME": ComponentKind.IDLE,
}
_PER_HOUR = (ComponentKind.CHARGING, ComponentKind.IDLE)
_USES = {
    "AD_HOC_PAYMENT": TariffUse.AD_HOC,
    "REGULAR": TariffUse.REGULAR,
}
# Rounding the energy up to the next kWh costs less than one kWh more and is ignored.
_MAX_ENERGY_STEP_WH = 1000

_REPEATS_WITHOUT_CHANGE = {
    "ELC": "On 2026-12-22 it published tariffs with an occupancy fee of 0.40 EUR per minute again, although those"
    " with 0.50 EUR were newer. Its website states 0.50 EUR.",
}
"""Operators, by the party of the tariff, for which it is proven that publishing a tariff again without a change
does not put its fees in force again. The proof does not extend to prices per kWh."""

_WEEKDAYS = {
    name: day for day, name in enumerate(("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"))
}


class _Skip(Exception):
    """The point cannot be used, for the reason given."""


@dataclass(frozen=True)
class _Version:
    """One version of a tariff, valid from `tariff.valid_from`."""

    tariff: RawTariff
    updated: datetime | None
    id: tuple[str, str] | None = None
    """Party and ID of the tariff. None if it has no readable ID."""
    stated_start: str | None = None

    @property
    def content(self) -> tuple[object, ...]:
        """Everything but the times of publication."""
        return self.stated_start, replace(self.tariff, valid_from=None)


def download_files(directory: Path) -> tuple[Path, Path]:
    """Downloads both files, one after the other, and returns their paths: points, tariffs."""
    points, tariffs = directory / "points.csv", directory / "tariffs.csv"
    download(POINTS_URL, points)
    download(TARIFFS_URL, tariffs)
    return points, tariffs


def read_points(points: Path, tariffs: Path, problems: Counter[str]) -> Iterator[ChargingPoint]:
    """All usable charging points, those of Tesla included.

    Points that are left out and unreadable tariffs are counted in `problems` by reason.
    """
    versions = _versions_by_point(_rows(tariffs), problems)
    seen: set[str] = set()
    result: list[ChargingPoint] = []
    for row in _rows(points):
        try:
            point = _point(row, versions)
            if point.point_id in seen:
                raise _Skip("point: ID occurs twice")
        except _Skip as reason:
            problems[str(reason)] += 1
            continue
        assert point.point_id is not None
        seen.add(point.point_id)
        result.append(point)
    yield from _without_doubtful_unmarked(result)


def _rows(path: Path) -> Iterator[dict[str, str]]:
    csv.field_size_limit(_MAX_FIELD_LENGTH)
    with path.open(encoding="utf-8-sig", newline="") as file:
        for row in csv.DictReader(file):
            # Missing fields at the end of a row are None, additional ones have the key None.
            yield {key: value or "" for key, value in row.items() if key is not None}


def _point(row: Mapping[str, str], versions: Mapping[str, list[_Version]]) -> ChargingPoint:
    point_id = row["id_pdc_itinerance"].strip()
    if not point_id:
        raise _Skip("point: no ID")
    latitude, longitude = _position(row["coordonneesXY"])
    area = _area_at(latitude, longitude)
    if area is None:
        raise _Skip("point: position not in France")
    of_point = _succession(versions.get(point_id, []))
    power = _power(row["puissance_nominale"])
    return ChargingPoint(
        source=SOURCE,
        country=area.country,
        time_zone=area.time_zone,
        latitude=latitude,
        longitude=longitude,
        point_id=point_id,
        evse_id=point_id,
        operator=row["nom_operateur"].strip() or None,
        party=f"{point_id[:2]}*{point_id[2:5]}" if len(point_id) > 5 else None,
        site_name=row["nom_station"].strip() or None,
        power_kw=power,
        current=_current(row, power),
        updated=_updated(of_point, row["date_maj"], area.time_zone),
        # A tariff can be listed in several versions with the same content and start.
        tariffs=tuple(dict.fromkeys(version.tariff for version in of_point)),
    )


def _position(text: str) -> tuple[float, float]:
    """Latitude and longitude from "[longitude, latitude]"."""
    try:
        longitude, latitude = (float(value) for value in json.loads(text))
    except (TypeError, ValueError) as error:
        raise _Skip("point: unreadable position") from error
    return latitude, longitude


def _area_at(latitude: float, longitude: float) -> _Area | None:
    return next((a for a in _AREAS if a.south <= latitude <= a.north and a.west <= longitude <= a.east), None)


def _power(text: str) -> float | None:
    """In kW. Values that no charger can have are often in another unit and count as unknown."""
    try:
        power = float(text)
    except ValueError:
        return None
    return power if _PLAUSIBLE_KW[0] <= power <= _PLAUSIBLE_KW[1] else None


def _current(row: Mapping[str, str], power: float | None) -> Current | None:
    """The current at which the point reaches its power, as far as its plugs tell."""

    def has(*plugs: str) -> bool:
        return any(row[f"prise_type_{plug}"].strip().lower() == "true" for plug in plugs)

    dc, ac = has("combo_ccs", "chademo"), has("2", "ef")
    if dc and ac:
        # Public AC charging ends at 43 kW.
        return Current.DC if power is not None and power > 43 else None
    return Current.DC if dc else Current.AC if ac else None


def _updated(versions: Iterable[_Version], changed_on: str, time_zone: str) -> datetime | None:
    """The time of the last tariff that can be used, or of the point if it has none.

    The time of the point says nothing about the age of its price.
    """
    by_use = _last_by_use(versions)
    times = [v.updated for v in by_use[TariffUse.AD_HOC] or by_use[TariffUse.UNSTATED] if v.updated is not None]
    if times:
        return max(times)
    try:
        return datetime.combine(date.fromisoformat(changed_on.strip()), time(), ZoneInfo(time_zone))
    except ValueError:
        return None


def _last_by_use(versions: Iterable[_Version]) -> dict[TariffUse, list[_Version]]:
    """For each use the tariffs with the latest start."""
    by_use: dict[TariffUse, list[_Version]] = defaultdict(list)
    for version in versions:
        last = by_use[version.tariff.use]
        if last and _start(version) > _start(last[0]):
            last.clear()
        if not last or _start(version) == _start(last[0]):
            last.append(version)
    return by_use


def _start(version: _Version) -> datetime:
    return version.tariff.valid_from or _EARLIEST


def _succession(versions: Sequence[_Version]) -> list[_Version]:
    """The tariffs of a point, each valid until the next one starts.

    The register never changes or deletes a tariff. It defines that the one with the latest start
    applies, and that an earlier one does not return when that one ends. Tariffs marked as ad hoc
    are kept apart from the others, so that a later one without this mark does not end them.
    Tariffs with the same start remain side by side.

    The register takes the time of publication as the start, even if an operator publishes a tariff
    again without a change. If another tariff was new in between, it is not known which one applies,
    so both remain. Only for the operators in `_REPEATS_WITHOUT_CHANGE` the new one alone remains,
    provided that both have the same prices per kWh.
    """
    by_use: dict[TariffUse, list[tuple[_Version, datetime]]] = defaultdict(list)
    result: list[_Version] = []
    for version, first_start in _newest_versions(versions):
        if version.tariff.valid_from is None or first_start is None:
            # Without a readable start it is not known what the tariff replaces, so it remains beside all others.
            result.append(version)
        else:
            by_use[version.tariff.use].append((version, first_start))
    for of_use in by_use.values():
        starts = sorted({_start(version) for version, _ in of_use})
        for start, following in pairwise([*starts, None]):
            assert start is not None
            begun = [(version, first) for version, first in of_use if _start(version) <= start]
            newest_start = max(first for _, first in begun)
            published = [version for version, _ in begun if _start(version) == start]
            newest = [version for version, first in begun if first == newest_start]
            selected = newest if _is_mere_repetition(published, newest) else [*published, *newest]
            for version in selected:
                ends = [end for end in (version.tariff.valid_until, following) if end is not None]
                end = min(ends, default=None)
                if version in published or end is None or start < end:
                    result.append(_valid(version, start, end))
    return result


def _is_mere_repetition(published: Iterable[_Version], newest: Iterable[_Version]) -> bool:
    """Whether the newest tariffs still apply although others were published again after them."""
    return all(v.id is not None and v.id[0] in _REPEATS_WITHOUT_CHANGE for v in published) and (
        {_energy_prices(v.tariff) for v in published} == {_energy_prices(v.tariff) for v in newest}
    )


def _energy_prices(tariff: RawTariff) -> tuple[PriceComponent, ...]:
    return tuple(c for c in tariff.components if c.kind is ComponentKind.ENERGY)


def _valid(version: _Version, start: datetime, end: datetime | None) -> _Version:
    return replace(version, tariff=replace(version.tariff, valid_from=start, valid_until=end))


def _newest_versions(versions: Sequence[_Version]) -> Iterator[tuple[_Version, datetime | None]]:
    """The last version of each tariff ID, and since when it has been published with the same content."""
    by_id: dict[tuple[str, str], list[_Version]] = defaultdict(list)
    for version in versions:
        if version.id is None or version.updated is None:
            yield version, version.tariff.valid_from
        else:
            by_id[version.id].append(version)
    for of_id in by_id.values():
        newest = max(v.updated for v in of_id if v.updated is not None)
        earlier = sorted((v for v in of_id if v.updated != newest), key=lambda v: v.updated or newest, reverse=True)
        for version in of_id:
            if version.updated != newest:
                continue
            first_start = version.tariff.valid_from
            for before in earlier:
                if before.content != version.content or before.tariff.valid_from is None:
                    break
                first_start = min(first_start or before.tariff.valid_from, before.tariff.valid_from)
            yield version, first_start


def _without_doubtful_unmarked(points: list[ChargingPoint]) -> Iterator[ChargingPoint]:
    """Makes unmarked tariffs unusable where the operator has different ones for paying without a contract.

    If an operator marks its ad-hoc tariffs, and they differ from the unmarked ones of the same point,
    its unmarked tariffs are meant for customers with a contract, also at points without a marked one.
    """
    doubtful: set[str] = set()
    for point in points:
        by_use = _last_by_use(_Version(tariff, None) for tariff in point.tariffs)
        marked, unmarked = (
            {_comparable(v.tariff) for v in by_use[use]} for use in (TariffUse.AD_HOC, TariffUse.UNSTATED)
        )
        if marked and unmarked and marked != unmarked:
            doubtful.update(_operator_keys(point))
    for point in points:
        uses = {tariff.use for tariff in point.tariffs}
        if (
            TariffUse.UNSTATED in uses
            and TariffUse.AD_HOC not in uses
            and not doubtful.isdisjoint(_operator_keys(point))
        ):
            unsupported = frozenset({"not marked as ad hoc"})
            point = replace(
                point, tariffs=tuple(replace(t, unsupported=t.unsupported | unsupported) for t in point.tariffs)
            )
        yield point


def _operator_keys(point: ChargingPoint) -> set[str]:
    return {key.casefold() for key in (point.operator, point.party) if key}


def _comparable(tariff: RawTariff) -> tuple[object, ...]:
    """The prices of a tariff, without differences that come from rounding in the source's calculations."""
    components = frozenset(replace(c, price=None if c.price is None else round(c.price, 4)) for c in tariff.components)
    return tariff.currency, tariff.tax, components


def _versions_by_point(rows: Iterable[Mapping[str, str]], problems: Counter[str]) -> dict[str, list[_Version]]:
    result: dict[str, list[_Version]] = defaultdict(list)
    for row in rows:
        try:
            point_ids = json.loads(row["id_pdc_itinerance"])
            if not isinstance(point_ids, list):
                raise ValueError
        except ValueError:
            problems["tariff: unreadable list of points"] += 1
            continue
        version = _version(row, problems)
        for point_id in {i.strip() for i in point_ids if isinstance(i, str)}:
            result[point_id].append(version)
    return result


def _version(row: Mapping[str, str], problems: Counter[str]) -> _Version:
    """The tariff of a row. If it is unreadable, it has an unreadable price, so that no earlier one is used instead."""
    # The column is the later one of the start and the last change of the tariff.
    start = _moment(row["start"])
    end = _moment(row["end"]) if row["end"].strip() else None
    try:
        raw = json.loads(row["raw"], parse_float=Decimal)
        if start is None or (end is None and row["end"].strip()):
            raise ValueError("unreadable validity")
        tariff = RawTariff(
            currency=str(raw.get("currency") or ""),
            components=(*(c for element in raw["elements"] for c in _components(element)), *_minimum(raw)),
            tax=_tax(raw),
            use=_use(raw.get("type")),
            valid_from=start,
            valid_until=end,
            unsupported=_unsupported(raw),
        )
        return _Version(
            tariff,
            _moment(raw.get("last_updated")),
            (str(raw.get("party_id")), str(raw["id"])) if raw.get("id") else None,
            raw.get("start_date_time"),
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        problems["tariff: unreadable"] += 1
        unreadable = PriceComponent(ComponentKind.ENERGY, None)
        return _Version(RawTariff("", (unreadable,), use=TariffUse.AD_HOC, valid_from=start), None)


def _moment(text: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else None


def _use(tariff_type: str | None) -> TariffUse:
    if not tariff_type:
        return TariffUse.UNSTATED
    return _USES.get(tariff_type, TariffUse.OTHER)


def _tax(raw: Mapping[str, Any]) -> Tax:
    """OCPI 2.3 states it in `tax_included`. In OCPI 2.2, a price for which a VAT rate is given is net.

    If both are missing, some operators state net prices and others gross ones.
    """
    included = raw.get("tax_included")
    if included in ("YES", "NO"):
        return Tax.GROSS if included == "YES" else Tax.NET
    components = [c for element in raw["elements"] for c in element["price_components"]]
    has_rate = bool(components) and all(c.get("vat") is not None for c in components)
    return Tax.NET if included is None and has_rate else Tax.UNSTATED


def _components(element: Mapping[str, Any]) -> list[PriceComponent]:
    restrictions = {name: value for name, value in (element.get("restrictions") or {}).items() if value is not None}
    if "reservation" in restrictions:
        return []
    conditions = _conditions(restrictions)
    return [_component(c, conditions) for c in element["price_components"]]


def _minimum(raw: Mapping[str, Any]) -> list[PriceComponent]:
    """The minimum price per session. OCPI states it without and, usually, also with VAT."""
    stated = raw.get("min_price")
    if stated is None:
        return []
    if not isinstance(stated, Mapping):
        return [PriceComponent(ComponentKind.MINIMUM, _number(stated))]
    net, gross = _number(stated.get("excl_vat")), _number(stated.get("incl_vat"))
    if gross is not None and (gross == 0 or net is None or gross > net):
        return [PriceComponent(ComponentKind.MINIMUM, gross, tax=Tax.GROSS)]
    # Without VAT in the higher amount, that amount is no price including VAT.
    return [PriceComponent(ComponentKind.MINIMUM, net, tax=Tax.NET)]


def _unsupported(raw: Mapping[str, Any]) -> frozenset[str]:
    steps = [c.get("step_size") for e in raw["elements"] for c in e["price_components"] if c["type"] == "ENERGY"]
    has_large_step = any(step is not None and not step <= _MAX_ENERGY_STEP_WH for step in steps)
    return frozenset({"step_size of ENERGY"}) if has_large_step else frozenset()


def _component(raw: Mapping[str, Any], conditions: Conditions) -> PriceComponent:
    kind = _KINDS.get(raw["type"])
    if kind is None:
        # A price of an unknown kind is a condition as well: without it, the total would be too low.
        kind = ComponentKind.MINUTE
        conditions = replace(conditions, other=conditions.other | {str(raw["type"])})
    price = _number(raw.get("price"))
    if price is not None and kind in _PER_HOUR:
        price /= 60
    step = raw.get("step_size") if kind in _PER_HOUR else None
    return PriceComponent(
        kind, price, _number(raw.get("vat")), conditions, step_seconds=None if step is None else int(step)
    )


def _number(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _conditions(restrictions: Mapping[str, Any]) -> Conditions:
    """Every restriction that is unknown, unreadable or has no field of its own ends up in `other`."""
    known: dict[str, Any] = {}
    other: set[str] = set()
    for name, value in restrictions.items():
        try:
            field, read = _READERS[name]
            known[field] = read(value)
        except (KeyError, TypeError, ValueError):
            other.add(name)
    return Conditions(**known, other=frozenset(other))


def _days(names: list[str]) -> frozenset[int]:
    if not isinstance(names, list):
        raise TypeError
    # An empty list restricts nothing.
    return frozenset(_WEEKDAYS[name] for name in names) or EVERY_DAY


def _whole_minutes(seconds: int | Decimal) -> int:
    """Rounded down, so that a fee is never announced later than it starts, and consecutive steps still meet."""
    if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError
    return int(seconds // 60)


def _kilowatts(value: Any) -> Decimal:
    number = _number(value)
    if number is None:
        raise ValueError
    return number


_READERS: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "day_of_week": ("days", _days),
    "start_time": ("start", time.fromisoformat),
    "end_time": ("end", time.fromisoformat),
    "start_date": ("valid_from", date.fromisoformat),
    "end_date": ("valid_until", date.fromisoformat),
    "min_duration": ("from_minute", _whole_minutes),
    "max_duration": ("until_minute", _whole_minutes),
    "min_power": ("min_power", _kilowatts),
    "max_power": ("max_power", _kilowatts),
}
