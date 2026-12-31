"""The common site model.

The first half is what each source adapter delivers, one `ChargingPoint` per charging point, with
the tariffs as the source states them. The second half is what is published: one `Site` per operator
and position, with prices including VAT.
"""

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum, StrEnum

MINUTES_PER_DAY = 1440
EVERY_DAY = frozenset(range(7))
FAST_FROM_KW = 50


class Current(StrEnum):
    AC = "AC"
    DC = "DC"


class Tax(Enum):
    """Whether a tariff states its prices with VAT."""

    GROSS = "gross"
    NET = "net"
    UNSTATED = "unstated"


class TariffUse(Enum):
    """For whom the source says a tariff is meant, in OCPI by the `type` of the tariff."""

    AD_HOC = "ad hoc"
    """`AD_HOC_PAYMENT`: for paying without a contract."""
    REGULAR = "regular"
    """`REGULAR`: by the definition of OCPI for charging with a card. Used only for the operators listed in
    `prices.REGULAR_TARIFFS_IN_USE`."""
    OTHER = "other"
    """`PROFILE_CHEAP`, `PROFILE_FAST`, `PROFILE_GREEN` and every type not named here. Never used."""
    UNSTATED = "unstated"
    """No type, by the definition of OCPI valid for all sessions. Used if no ad-hoc tariff is valid."""


class ComponentKind(StrEnum):
    ENERGY = "energy"
    """Price per kWh."""
    START = "start"
    """Once per session."""
    MINIMUM = "minimum"
    """The least amount that a session costs, in OCPI `min_price`. Not paid in addition."""
    MINUTE = "minute"
    """Per minute of the session, whether the car is charging or not."""
    CHARGING = "charging"
    """Per minute in which the car is charging, in OCPI `TIME`."""
    IDLE = "idle"
    """Per minute in which the car is connected but not charging, in OCPI `PARKING_TIME`."""


@dataclass(frozen=True)
class Conditions:
    """When a price component applies. The default is always.

    Ranges are passed on as the source states them, even if they are empty or reversed.
    A condition that has no field here must be named in `other`; leaving it out would turn a
    conditional price into an unconditional one.
    """

    days: frozenset[int] = EVERY_DAY
    """Weekdays as in `date.weekday()`: 0 is Monday."""
    start: time | None = None
    """Local time from which the component applies. After `end` if the range crosses midnight."""
    end: time | None = None
    """Local time until which the component applies, exclusive. 00:00 and 23:59 mean the end of the day."""
    valid_from: date | None = None
    """First local day."""
    valid_until: date | None = None
    """The local day after the last one."""
    from_minute: int = 0
    """Minutes since the start of the session."""
    until_minute: int | None = None
    """Minutes since the start of the session, exclusive."""
    min_power: Decimal | None = None
    """The component applies while the car charges with at least this many kW."""
    max_power: Decimal | None = None
    """The component applies while the car charges with less than this many kW."""
    other: frozenset[str] = frozenset()
    """Names of all further conditions, for example battery level or energy."""

    def __post_init__(self) -> None:
        if not self.days or not self.days <= EVERY_DAY:
            raise ValueError(f"Not a set of weekdays: {self.days}")


@dataclass(frozen=True)
class PriceComponent:
    kind: ComponentKind
    price: Decimal | None
    """Per kWh, session or minute, in the tariff's currency. None if the source's value is unreadable."""
    vat_percent: Decimal | None = None
    """The VAT rate stated by the source, 20 for 20%."""
    conditions: Conditions = Conditions()
    tax: Tax | None = None
    """Whether this price includes VAT. None if it is the same as for the whole tariff."""
    step_seconds: int | None = None
    """Prices per minute only: the time is billed in started blocks of this length, in OCPI `step_size`."""
    own_vat_percent: Decimal | None = None
    """The VAT rate of this price where it is not the standard rate of the country. Set by an adapter from what it
    knows about the operator, never from what the source states."""


@dataclass(frozen=True)
class RawTariff:
    """A tariff as the source states it, with the components in the order of the source."""

    currency: str
    components: tuple[PriceComponent, ...]
    tax: Tax = Tax.UNSTATED
    use: TariffUse = TariffUse.UNSTATED
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    """Exclusive."""
    unsupported: frozenset[str] = frozenset()
    """Names of all terms of the tariff that can make a session more expensive and have no field here.
    If there are any, the price is unknown. A maximum price per session need not be named."""

    def __post_init__(self) -> None:
        _require_aware(self.valid_from)
        _require_aware(self.valid_until)


@dataclass(frozen=True)
class ChargingPoint:
    source: str
    """Key of the source, without a slash."""
    country: str
    """ISO 3166-1 alpha-2 code of the country in which the point is located, not the operator's."""
    time_zone: str
    """IANA name of the time zone at the position."""
    latitude: float
    longitude: float
    sub_source: str | None = None
    """The data provider within a source that collects several."""
    point_id: str | None = None
    """The ID under which the source's live status lists the point."""
    evse_id: str | None = None
    operator: str | None = None
    party: str | None = None
    """Country and party code of the operator, for example `DE*ABC`."""
    site_name: str | None = None
    power_kw: float | None = None
    current: Current | None = None
    updated: datetime | None = None
    """When the source last changed or confirmed this data; not the time of the download."""
    tariffs: tuple[RawTariff, ...] = ()

    def __post_init__(self) -> None:
        if not (-90 <= self.latitude <= 90 and -180 <= self.longitude <= 180):
            raise ValueError(f"Not a position: {self.latitude}, {self.longitude}")
        if "/" in self.source:
            raise ValueError(f"Slash in source key: {self.source}")
        _require_aware(self.updated)

    @property
    def source_key(self) -> str:
        return self.source if self.sub_source is None else f"{self.source}/{self.sub_source}"

    @property
    def matching_id(self) -> str | None:
        """The EVSE ID in the form in which IDs of different sources can be compared."""
        return None if self.evse_id is None else normalise_evse_id(self.evse_id)


def normalise_evse_id(evse_id: str) -> str | None:
    """Letters and digits only, in upper case. None if nothing is left."""
    return "".join(c for c in evse_id.upper() if c.isascii() and c.isalnum()) or None


def _require_aware(moment: datetime | None) -> None:
    if moment is not None and moment.tzinfo is None:
        raise ValueError(f"Time without time zone: {moment}")


@dataclass(frozen=True)
class Window:
    """When a published price or fee applies, in local time of the site."""

    days: int = 127
    """One bit per calendar day: 1 is Monday, 64 is Sunday."""
    start: int = 0
    end: int = MINUTES_PER_DAY
    """Minutes of the day, `end` exclusive. Never crosses midnight."""
    valid_from: datetime | None = None
    valid_until: datetime | None = None


@dataclass(frozen=True)
class EnergyPrice:
    price: Decimal
    window: Window = Window()


@dataclass(frozen=True)
class Fee:
    kind: ComponentKind
    price: Decimal
    after: int = 0
    """Minutes since the start of the session. Replaces a fee of the same kind with a lower value."""
    window: Window = Window()
    step: int = 1
    """Fees per minute only: the time is billed in started blocks of this many minutes."""


class Approximate(StrEnum):
    """Why prices are only approximate: they are known for another way of paying than on the spot."""

    CARD = "card"
    """The price for the operator's own charging card. Paying on the spot can cost a different amount."""
    ROAMING = "roaming"
    """Probably includes a surcharge for charging cards of other providers."""


@dataclass(frozen=True)
class Tariff:
    """Prices including VAT. At a time that no energy price covers, the price is unknown."""

    currency: str
    prices: tuple[EnergyPrice, ...]
    fees: tuple[Fee, ...] = ()
    approximate: Approximate | None = None
    """None for a price that is what paying on the spot costs."""


@dataclass(frozen=True)
class PowerClass:
    """Points of a site that have power, current, tariff and source in common."""

    source_key: str
    points: int
    power_kw: float | None = None
    current: Current | None = None
    tariff: Tariff | None = None
    updated: datetime | None = None
    """The oldest time of the points. None if it is missing for any of them."""
    point_ids: tuple[str, ...] = ()

    @property
    def is_fast(self) -> bool:
        return self.power_kw is not None and self.power_kw >= FAST_FROM_KW


@dataclass(frozen=True)
class Site:
    latitude: float
    longitude: float
    country: str
    time_zone: str
    operator: str | None = None
    name: str | None = None
    classes: tuple[PowerClass, ...] = ()

    @property
    def has_priced_fast_class(self) -> bool:
        """Whether the site belongs in the layer of priced fast chargers."""
        return any(c.is_fast and c.tariff is not None for c in self.classes)
