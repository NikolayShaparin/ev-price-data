"""France: QualiCharge, the national register of charging points and their tariffs.

Two CSV files: one row per charging point, and one row per version of a tariff with the IDs of its
points. The tariff itself is a JSON object that follows OCPI 2.2 or 2.3.
"""

import csv
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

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
from ..vat import including_vat, reading_of_unlabelled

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

_REPEATS_WITHOUT_CHANGE = {
    "ELC": "On 2026-12-22 it published tariffs with an occupancy fee of 0.40 EUR per minute again, although those"
    " with 0.50 EUR were newer. Its website states 0.50 EUR.",
}
"""Operators, by the party of the tariff, for which it is proven that publishing a tariff again without a change
does not put its fees in force again. The proof does not extend to prices per kWh."""

# Operators are recognised by the start of the EVSE ID in the form of `ChargingPoint.matching_id`.
_EBORN = "FREBN"
_PLENITUDE = "FRPLN"
"""Plenitude On The Road. Its terms list a fee for parking and its website a higher price per kWh after 60 minutes,
but the source states a fee of 0 and no later price (https://www.eniplenitude.fr/mobilite-electrique/tarifs)."""

# eborn, as published at https://eborn.fr/tarifs/ for paying without a subscription, in EUR with VAT, read on
# 2026-12-26. The source still states two older prices per kWh.
_EBORN_OLD_SLOW_PRICE = Decimal("0.371")
_EBORN_SLOW_PRICE = Decimal("0.433")
_EBORN_SLOW_UP_TO_KW = 25
_EBORN_OLD_MEDIUM_PRICE = Decimal("0.504")
_EBORN_MEDIUM_PRICE = Decimal("0.573")
# From its terms of use, which the source lacks. They also say that all prices are indexed on every 1 January.
_EBORN_MINIMUM = PriceComponent(ComponentKind.MINIMUM, Decimal("0.50"), tax=Tax.GROSS)
_EBORN_NEXT_INDEXATION = date(2027, 1, 1)
_EBORN_OLD_PRICES_END = date(2027, 2, 1)
"""The first day without the prices from before the indexation. On 2027-01-01 the operator's page still stated them and
no new ones, and those of 2026 applied only from 2026-03-02. Read the page again before moving this day."""
_PRECISION = Decimal("0.0001")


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
    yield from with_current_rules(_without_doubtful_unmarked(result), problems)


def data_time(points: Path, tariffs: Path, run_time: datetime) -> datetime:
    """The newest time that the files state: `date_maj` of a point or the last update of a tariff.

    Times after `run_time` and placeholders do not count. `run_time` if no other time is left.
    """

    def stated() -> Iterator[datetime | None]:
        for row in _rows(points):
            yield _start_of_day(row["date_maj"], _AREAS[0].time_zone)
        for row in _rows(tariffs):
            try:
                yield _moment(json.loads(row["raw"]).get("last_updated"))
            except (AttributeError, KeyError, ValueError):
                continue

    usable = (t for t in stated() if t is not None and not ocpi.is_placeholder(t) and t <= run_time)
    return max(usable, default=run_time)


def with_current_rules(points: Iterable[ChargingPoint], problems: Counter[str]) -> Iterator[ChargingPoint]:
    """Points with the prices for which the source is known to be wrong or incomplete corrected or unknown.

    Applying the rules again changes nothing, so they also apply to points of an earlier run.
    """
    for point in points:
        operator_id = point.matching_id or ""
        if operator_id.startswith(_PLENITUDE) and point.tariffs:
            problems["point: price of Plenitude unknown, the source lacks its parking fee and later price"] += 1
            point = replace(point, tariffs=())
        elif operator_id.startswith(_EBORN):
            point = _with_eborn_rules(point, problems)
        yield point


def _with_eborn_rules(point: ChargingPoint, problems: Counter[str]) -> ChargingPoint:
    """The point with the current prices of eborn, its minimum per session and the end of the older prices.

    A tariff last updated before the indexation ends on `_EBORN_OLD_PRICES_END`. A later one is used as stated,
    except for the older prices: the source may have published the unchanged tariff again.
    """
    # A limit and not a check of today's date, because an earlier result can be published later.
    indexation = datetime.combine(_EBORN_NEXT_INDEXATION, time(), ZoneInfo(point.time_zone))
    last_end = datetime.combine(_EBORN_OLD_PRICES_END, time(), ZoneInfo(point.time_zone))
    reasons: set[str] = set()
    tariffs = []
    for tariff in point.tariffs:
        # The start of a tariff is never before its last update, but it can be after it. The time of the point
        # is the last update of its newest tariffs.
        is_old = any(moment is None or moment < indexation for moment in (tariff.valid_from, point.updated))
        tariff = _with_eborn_prices(point, tariff, is_old, reasons)
        if is_old:
            if tariff.valid_from is not None and tariff.valid_from >= indexation:
                # Announced before the indexation, so the amount may be from before it as well.
                changed = _without_energy_prices(tariff)
            else:
                end = min(tariff.valid_until or last_end, last_end)
                changed = replace(tariff, valid_until=end)
            if changed != tariff:
                reasons.add(f"point: price of eborn from before {_EBORN_NEXT_INDEXATION} ends on {_EBORN_OLD_PRICES_END}")
                tariff = changed
        # A minimum of 0 stands for a missing one. One with an unknown price stays, and so does the doubt.
        has_minimum = any(c.kind is ComponentKind.MINIMUM and c.price != 0 for c in tariff.components)
        if not has_minimum and any(c.price for c in tariff.components):
            reasons.add(f"point: minimum of eborn of {_EBORN_MINIMUM.price} EUR per session added")
            others = (c for c in tariff.components if c.kind is not ComponentKind.MINIMUM)
            tariff = replace(tariff, components=(*others, _EBORN_MINIMUM))
        tariffs.append(tariff)
    problems.update(reasons)
    return replace(point, tariffs=tuple(tariffs))


def _with_eborn_prices(point: ChargingPoint, tariff: RawTariff, is_old: bool, reasons: set[str]) -> RawTariff:
    """The tariff with each older price per kWh replaced by the current one, or unknown where that is not certain.

    In a tariff that is not old, the current price is never certain.
    """
    unlabelled = reading_of_unlabelled(point.source, point.sub_source, point.party, point.operator)
    components = []
    for c in tariff.components:
        amount = None
        if c.kind is ComponentKind.ENERGY and c.price is not None:
            amount = including_vat(c.price, c.tax or tariff.tax, c.vat_percent, point.country, unlabelled)
        # The source states amounts without VAT, so the amount with VAT is compared as it would be published.
        rounded = None if amount is None else amount.quantize(_PRECISION)
        if not is_old and rounded in (_EBORN_OLD_SLOW_PRICE, _EBORN_OLD_MEDIUM_PRICE):
            reasons.add(f"point: older price of eborn in a tariff updated from {_EBORN_NEXT_INDEXATION} unknown")
            c = replace(c, price=None)
        elif rounded == _EBORN_OLD_SLOW_PRICE:
            if point.power_kw is not None and point.power_kw <= _EBORN_SLOW_UP_TO_KW:
                reasons.add(_replaced(_EBORN_OLD_SLOW_PRICE, _EBORN_SLOW_PRICE))
                c = replace(c, price=_EBORN_SLOW_PRICE, tax=Tax.GROSS, vat_percent=None)
            else:
                reasons.add(
                    f"point: price of eborn of {_EBORN_OLD_SLOW_PRICE} EUR/kWh unknown above {_EBORN_SLOW_UP_TO_KW} kW"
                )
                c = replace(c, price=None)
        elif rounded == _EBORN_OLD_MEDIUM_PRICE:
            reasons.add(_replaced(_EBORN_OLD_MEDIUM_PRICE, _EBORN_MEDIUM_PRICE))
            c = replace(c, price=_EBORN_MEDIUM_PRICE, tax=Tax.GROSS, vat_percent=None)
        components.append(c)
    return replace(tariff, components=tuple(components))


def _replaced(old: Decimal, new: Decimal) -> str:
    return f"point: price of eborn of {old} EUR/kWh replaced by {new}"


def _without_energy_prices(tariff: RawTariff) -> RawTariff:
    components = tuple(replace(c, price=None) if c.kind is ComponentKind.ENERGY else c for c in tariff.components)
    return replace(tariff, components=components)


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
    times = [
        v.updated
        for v in by_use[TariffUse.AD_HOC] or by_use[TariffUse.UNSTATED]
        if v.updated is not None and not ocpi.is_placeholder(v.updated)
    ]
    if times:
        return max(times)
    return _start_of_day(changed_on, time_zone)


def _start_of_day(text: str, time_zone: str) -> datetime | None:
    """None if `text` is no date, or a placeholder."""
    try:
        day = date.fromisoformat(text.strip())
    except ValueError:
        return None
    return None if ocpi.is_placeholder(day) else datetime.combine(day, time(), ZoneInfo(time_zone))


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
            use=ocpi.tariff_use(raw.get("type")),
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
    """A time without time zone is unreadable."""
    return ocpi.moment(text, naive_is_utc=False)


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
    restrictions = ocpi.restrictions_of(element)
    if ocpi.is_reservation(restrictions):
        return []
    conditions = ocpi.conditions(restrictions)
    return [_component(c, conditions) for c in element["price_components"]]


def _minimum(raw: Mapping[str, Any]) -> list[PriceComponent]:
    """The minimum price per session. OCPI states it without and, usually, also with VAT."""
    stated = raw.get("min_price")
    if stated is None:
        return []
    if not isinstance(stated, Mapping):
        return [PriceComponent(ComponentKind.MINIMUM, ocpi.number(stated))]
    # Without VAT in the higher amount, that amount is no price including VAT.
    return [ocpi.minimum_price(stated, gross_must_exceed_net=True)]


def _unsupported(raw: Mapping[str, Any]) -> frozenset[str]:
    steps = [c.get("step_size") for e in raw["elements"] for c in e["price_components"] if c["type"] == "ENERGY"]
    has_large_step = any(ocpi.is_large_energy_step(step) for step in steps)
    return frozenset({"step_size of ENERGY"}) if has_large_step else frozenset()


def _component(raw: Mapping[str, Any], conditions: Conditions) -> PriceComponent:
    kind = ocpi.KINDS.get(raw["type"])
    if kind is None:
        # A price of an unknown kind is a condition as well: without it, the total would be too low.
        kind = ComponentKind.MINUTE
        conditions = replace(conditions, other=conditions.other | {str(raw["type"])})
    return ocpi.component(kind, raw, conditions, read_step=ocpi.step_as_stated)
