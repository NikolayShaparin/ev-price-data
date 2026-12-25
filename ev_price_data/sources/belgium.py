"""Belgium: selected open-licence providers from the `jeroentrappers/charging` NDJSON export.

Only `ecomovement` (CC BY 4.0), `monta` (CC BY 4.0) and `indigo` (ODbL 1.0) are read; the other
providers in the export have no confirmed redistribution licence.
"""

import json
import math
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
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

SOURCE = "charging_export"
INDEX_URL = "https://charging.appmire.be/api/export/index.json"
NDJSON_URL = "https://charging.appmire.be/api/export/ndjson/{region}.ndjson"

ALLOWED_CPOS: frozenset[str] = frozenset({"ecomovement", "monta", "indigo"})
"""Providers in the export whose reuse terms allow publication (see research/terms-it-at-be-ch-fr.md)."""

_PLAUSIBLE_KW = (1, 2000)
_EVSE_PARTY = re.compile(r"^([A-Z]{2})\*([A-Z0-9]{3})(?:\*|$)")
_UNKNOWN_TARIFF = RawTariff("", (PriceComponent(ComponentKind.ENERGY, None),), use=TariffUse.AD_HOC)

# Latitude and longitude of corners around Belgium with a small border margin.
# Coastal corner reaches into the North Sea so De Panne, De Haan, Blankenberge and Zeebrugge stay inside.
_OUTLINE = (
    (51.12, 2.48), (51.40, 3.30), (51.32, 3.65), (51.28, 4.10), (51.42, 4.25), (51.53, 4.46), (51.54, 4.78),
    (51.52, 5.05), (51.38, 5.20), (51.31, 5.56), (51.18, 5.86), (50.95, 5.80), (50.77, 5.66), (50.78, 6.12),
    (50.62, 6.22), (50.45, 6.38), (50.32, 6.45), (50.14, 6.22), (49.98, 6.06), (49.70, 5.90), (49.50, 5.88),
    (49.46, 5.45), (49.68, 5.10), (49.74, 4.86), (50.10, 4.80), (49.92, 4.40), (50.00, 4.12), (50.28, 4.18),
    (50.32, 3.70), (50.48, 3.48), (50.56, 3.22), (50.70, 3.05), (50.72, 2.75), (50.80, 2.52),
)  # fmt: skip


class _Skip(Exception):
    """The point cannot be used, for the reason given."""


def download_files(directory: Path) -> tuple[Path, list[Path]]:
    """Downloads the export manifest and all `BE-*` NDJSON files sequentially."""
    index_path = directory / "index.json"
    download(INDEX_URL, index_path)
    manifest = _read_json(index_path)
    regions = sorted(r for r in manifest.get("regions", []) if isinstance(r, str) and r.startswith("BE-"))
    if not regions:
        raise ValueError("No BE-* regions listed in charging export index.json")
    paths: list[Path] = []
    for region in regions:
        target = directory / f"{region}.ndjson"
        download(NDJSON_URL.format(region=region), target)
        paths.append(target)
    return index_path, paths


def data_time(index_path: Path) -> datetime:
    """The `generated_at` timestamp of the export manifest."""
    manifest = _read_json(index_path)
    moment = ocpi.moment(manifest.get("generated_at"), naive_is_utc=True)
    if moment is None:
        raise ValueError(f"Missing or unreadable generated_at in {index_path.name}")
    return moment


def read_points(paths: Sequence[Path], problems: Counter[str]) -> Iterator[ChargingPoint]:
    """All usable Belgian charging points from allowed CPOs (Tesla included for later removal)."""
    seen_ids: set[str] = set()
    for path in paths:
        with path.open("r", encoding="utf-8") as file:
            for line in file:
                text = line.strip()
                if not text:
                    continue
                try:
                    raw = json.loads(text, parse_float=Decimal)
                    point = _point(raw, problems)
                except _Skip as reason:
                    problems[str(reason)] += 1
                    continue
                except (ValueError, TypeError):
                    problems["point: unreadable"] += 1
                    continue
                if point.matching_id is not None:
                    if point.matching_id in seen_ids:
                        problems["point: EVSE ID occurs twice"] += 1
                        continue
                    seen_ids.add(point.matching_id)
                yield point


def _read_json(path: Path) -> Mapping[str, Any]:
    with path.open("rb") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise ValueError(f"Not an object: {path.name}")
    return data


def _point(raw: Any, problems: Counter[str]) -> ChargingPoint:
    if not isinstance(raw, dict):
        raise _Skip("point: unreadable")
    cpo = _text(raw.get("cpo_id"))
    if cpo not in ALLOWED_CPOS:
        raise _Skip("point: provider not enabled")
    if raw.get("private") is True:
        raise _Skip("point: private")
    latitude, longitude = _position(raw.get("lat"), raw.get("lon"))
    if not _is_in_belgium(latitude, longitude):
        raise _Skip("point: position not in Belgium")
    evse_id = _text(raw.get("evse_uid"))
    operator, site_name = _operator_and_name(raw)
    return ChargingPoint(
        source=SOURCE,
        sub_source=cpo,
        country="BE",
        time_zone="Europe/Brussels",
        latitude=latitude,
        longitude=longitude,
        point_id=evse_id,
        evse_id=evse_id,
        operator=operator,
        party=_party(evse_id),
        site_name=site_name,
        power_kw=_power(raw.get("power_kw")),
        current=_current(raw.get("current_type")),
        updated=None,
        tariffs=_tariffs(raw.get("tariff"), problems),
    )


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _position(lat_raw: Any, lon_raw: Any) -> tuple[float, float]:
    lat_num, lon_num = ocpi.number(lat_raw), ocpi.number(lon_raw)
    if lat_num is None or lon_num is None:
        raise _Skip("point: unreadable position")
    latitude, longitude = float(lat_num), float(lon_num)
    if not (math.isfinite(latitude) and math.isfinite(longitude) and -90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise _Skip("point: unreadable position")
    return latitude, longitude


def _is_in_belgium(latitude: float, longitude: float) -> bool:
    """Whether a ray eastward from the position crosses the outline an odd number of times."""
    inside = False
    for (lat1, lon1), (lat2, lon2) in pairwise((*_OUTLINE, _OUTLINE[0])):
        if (lat1 > latitude) != (lat2 > latitude):
            inside ^= longitude < lon1 + (lon2 - lon1) * (latitude - lat1) / (lat2 - lat1)
    return inside


def _operator_and_name(raw: Mapping[str, Any]) -> tuple[str | None, str | None]:
    name = _text(raw.get("name"))
    if name is not None and " · " in name:
        operator, site_name = name.split(" · ", 1)
        return _text(operator), _text(site_name) or _text(raw.get("address"))
    return None, name or _text(raw.get("address"))


def _party(evse_id: str | None) -> str | None:
    if evse_id is None:
        return None
    match = _EVSE_PARTY.match(evse_id)
    return f"{match[1]}*{match[2]}" if match else None


def _power(value: Any) -> float | None:
    number = ocpi.number(value)
    if number is None:
        return None
    kw = float(number)
    return kw if _PLAUSIBLE_KW[0] <= kw <= _PLAUSIBLE_KW[1] else None


def _current(value: Any) -> Current | None:
    text = _text(value)
    return Current.DC if text == "DC" else Current.AC if text == "AC" else None


def _tariffs(raw: Any, problems: Counter[str]) -> tuple[RawTariff, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        problems["tariff: unreadable"] += 1
        return (_UNKNOWN_TARIFF,)
    currency = _text(raw.get("currency"))
    elements = raw.get("elements")
    if currency is None or not isinstance(elements, list) or not elements:
        problems["tariff: unreadable"] += 1
        return (_UNKNOWN_TARIFF,)
    unsupported: set[str] = set()
    issue = _text(raw.get("issue"))
    if issue is not None:
        unsupported.add(f"export issue: {issue}")
    components: list[PriceComponent] = []
    for element in elements:
        if not isinstance(element, dict):
            problems["tariff: unreadable"] += 1
            return (_UNKNOWN_TARIFF,)
        restrictions = ocpi.restrictions_of(element)
        if ocpi.is_reservation(restrictions):
            continue
        base_conditions = ocpi.conditions(restrictions)
        pcs = element.get("price_components")
        if not isinstance(pcs, list):
            problems["tariff: unreadable"] += 1
            return (_UNKNOWN_TARIFF,)
        for pc in pcs:
            if not isinstance(pc, dict):
                problems["tariff: unreadable"] += 1
                return (_UNKNOWN_TARIFF,)
            pc_type = pc.get("type")
            kind = ocpi.KINDS.get(pc_type)
            if kind is None:
                unsupported.add(str(pc_type))
                continue
            if pc_type == "ENERGY" and ocpi.is_large_energy_step(ocpi.number(pc.get("step_size"))):
                unsupported.add("step_size of ENERGY")
            conditions = _with_after_minutes(base_conditions, pc.get("after_minutes"))
            components.append(ocpi.component(kind, pc, conditions, read_step=ocpi.step_if_readable, tax=Tax.UNSTATED))
    return (
        RawTariff(
            currency=currency,
            components=tuple(components),
            use=TariffUse.UNSTATED,
            unsupported=frozenset(unsupported),
        ),
    )


def _with_after_minutes(base: Conditions, raw_after: Any) -> Conditions:
    if raw_after is None:
        return base
    value = ocpi.number(raw_after)
    if value is None or value < 0 or value != int(value):
        return Conditions(
            days=base.days,
            start=base.start,
            end=base.end,
            valid_from=base.valid_from,
            valid_until=base.valid_until,
            from_minute=base.from_minute,
            until_minute=base.until_minute,
            min_power=base.min_power,
            max_power=base.max_power,
            other=base.other | {"after_minutes"},
        )
    return Conditions(
        days=base.days,
        start=base.start,
        end=base.end,
        valid_from=base.valid_from,
        valid_until=base.valid_until,
        from_minute=max(base.from_minute, int(value)),
        until_minute=base.until_minute,
        min_power=base.min_power,
        max_power=base.max_power,
        other=base.other,
    )
