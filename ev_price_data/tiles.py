"""Writes sites as the records of a tile file, as described in docs/format.md."""

import json
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from .model import EnergyPrice, Fee, PowerClass, Site, Tariff, Window

SCHEMA = 1

type Record = dict[str, Any]


def tile_document(sites: Sequence[Site]) -> Record:
    """The content of one tile file with the given sites, of which there must be at least one."""
    zones = Counter(site.time_zone for site in sites)
    default_zone = min(zones, key=lambda zone: (-zones[zone], zone))
    # The position of a tariff in the file, in order of first use.
    tariffs: dict[Tariff, int] = {}
    site_records = [_site(site, default_zone, tariffs) for site in sites]
    return {
        "schema": SCHEMA,
        "timeZone": default_zone,
        "tariffs": [_tariff(tariff) for tariff in tariffs],
        "sites": site_records,
    }


def to_json(document: Record) -> bytes:
    # Lone surrogates, which can be in an ID, cannot be written as UTF-8 and are left out.
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8", "ignore")


def _site(site: Site, default_zone: str, tariffs: dict[Tariff, int]) -> Record:
    return without_none(
        lat=site.latitude,
        lon=site.longitude,
        country=site.country,
        timeZone=None if site.time_zone == default_zone else site.time_zone,
        operator=site.operator,
        name=site.name,
        classes=[_power_class(c, tariffs) for c in site.classes],
    )


def _power_class(power_class: PowerClass, tariffs: dict[Tariff, int]) -> Record:
    power = power_class.power_kw
    tariff = power_class.tariff
    return without_none(
        kw=int(power) if power is not None and power.is_integer() else power,
        current=power_class.current,
        points=power_class.points,
        tariff=None if tariff is None else tariffs.setdefault(tariff, len(tariffs)),
        source=power_class.source_key,
        updated=timestamp(power_class.updated),
        ids=list(power_class.point_ids) or None,
    )


def _tariff(tariff: Tariff) -> Record:
    return without_none(
        currency=tariff.currency,
        prices=[_price(price) for price in tariff.prices],
        fees=[_fee(fee) for fee in tariff.fees] or None,
        approximate=tariff.approximate,
    )


def _price(price: EnergyPrice) -> Record:
    return {"price": _millionths(price.price), **_window(price.window)}


def _fee(fee: Fee) -> Record:
    after = {"after": fee.after} if fee.after else {}
    step = {"step": fee.step} if fee.step > 1 else {}
    return {"kind": fee.kind, "price": _millionths(fee.price), **after, **step, **_window(fee.window)}


def _window(window: Window) -> Record:
    always = Window()
    return without_none(
        days=window.days if window.days != always.days else None,
        start=window.start if window.start != always.start else None,
        end=window.end if window.end != always.end else None,
        validFrom=timestamp(window.valid_from),
        validUntil=timestamp(window.valid_until),
    )


def _millionths(amount: Decimal) -> int:
    return int(amount * 1_000_000)


def timestamp(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    # Not strftime: on Linux its "%Y" does not fill a year before 1000 up to four digits.
    return moment.astimezone(UTC).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


def without_none(**fields: Any) -> Record:
    return {key: value for key, value in fields.items() if value is not None}
