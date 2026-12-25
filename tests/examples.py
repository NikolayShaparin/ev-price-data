"""Short ways to build hand-written test data."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from ev_price_data.model import ChargingPoint, ComponentKind, Conditions, PriceComponent, RawTariff, Tax

NOW = datetime(2026, 7, 1, 12, tzinfo=UTC)
UNITS_PER_EURO = {"CHF": Decimal("0.93")}


def component(
    price: str | None,
    kind: ComponentKind = ComponentKind.ENERGY,
    vat: str | None = None,
    tax: Tax | None = None,
    step_seconds: int | None = None,
    **conditions: Any,
) -> PriceComponent:
    return PriceComponent(
        kind,
        None if price is None else Decimal(price),
        None if vat is None else Decimal(vat),
        Conditions(**conditions),
        tax,
        step_seconds,
    )


def tariff(*components: PriceComponent | str, tax: Tax = Tax.GROSS, currency: str = "EUR", **fields: Any) -> RawTariff:
    """A bare string is an energy price without conditions."""
    parts = tuple(component(c) if isinstance(c, str) else c for c in components)
    return RawTariff(currency, parts, tax, **fields)


def point(*tariffs: RawTariff, **fields: Any) -> ChargingPoint:
    defaults: dict[str, Any] = dict(
        source="test", country="DE", time_zone="Europe/Berlin", latitude=48.1351, longitude=11.582
    )
    return ChargingPoint(**{**defaults, **fields}, tariffs=tariffs)
