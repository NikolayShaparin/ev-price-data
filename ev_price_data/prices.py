"""Price rules: turns the tariffs of a source into one ad-hoc tariff including VAT, or into none.

A price that is uncertain in any way is left out, because a missing price is better than a wrong one.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal
from itertools import pairwise
from typing import NamedTuple
from zoneinfo import ZoneInfo

from .model import (
    MINUTES_PER_DAY,
    Approximate,
    ChargingPoint,
    ComponentKind,
    Conditions,
    EnergyPrice,
    Fee,
    PriceComponent,
    RawTariff,
    Tariff,
    TariffUse,
    Tax,
    Window,
)
from .vat import including_vat, is_excluded, reading_of_unlabelled

MIN_EUR_PER_KWH = Decimal("0.05")
MAX_EUR_PER_KWH = Decimal("2.00")
MAX_EUR_PER_FEE = {
    # The highest starting fees found in the French and Dutch registers are about 5 EUR.
    ComponentKind.START: Decimal(10),
    # The highest found is 1 EUR. An amount reserved on a bank card, often 50 EUR and more, is no minimum.
    ComponentKind.MINIMUM: Decimal(10),
    # The highest found that can be meant are about 1.20 EUR. A higher one is usually a price per hour.
    ComponentKind.MINUTE: Decimal(2),
    ComponentKind.CHARGING: Decimal(2),
    ComponentKind.IDLE: Decimal(2),
}

REGULAR_TARIFFS_IN_USE: dict[tuple[str, str], str] = {
    ("sfoe", "CH*FAS"): (
        "The tariff is of the type REGULAR; with 8.1% VAT added, 0.6938 CHF equals Fastned's published price of"
        " 0.75 CHF."
    ),
}
"""Operators whose tariffs of the type `REGULAR` apply without a contract, by source and party, with the reason.
Such a tariff is used only at points that have no tariff marked as ad hoc."""


class Marking(NamedTuple):
    approximate: Approximate
    reason: str


APPROXIMATE_PRICES: dict[tuple[str, str], Marking] = {
    ("ndw", "NL*NUO"): Marking(
        Approximate.CARD,
        "All tariffs are of the type REGULAR. With 21% added, they equal the operator's published rates for its"
        " charging card (https://incharge.vattenfall.nl/en/our-network/our-rates). What guests pay is not published.",
    ),
    ("ndw", "NL*EFL"): Marking(
        Approximate.ROAMING,
        "The tariffs have no type, and many amounts look like a round price plus 0.03 without VAT. The operator"
        " lists surcharges for roaming cards"
        " (https://help.e-flux.io/en/articles/16453076-payment-fees-explained-scan2pay-tap2pay-and-roaming-cards).",
    ),
}
"""Operators whose prices are known only for another way of paying, by source and party, with the evidence.
Their prices are published as approximate, unless an ad-hoc tariff of the point is valid. The reason `CARD`
also makes their `REGULAR` tariffs usable, as in `REGULAR_TARIFFS_IN_USE`."""

_PRECISION = Decimal("0.0001")
# Far above every price in any currency. Larger numbers could exceed what can be calculated.
_LARGEST_NUMBER = 1_000_000
_MINUTES_PER_YEAR = 365 * MINUTES_PER_DAY
_PER_MINUTE = (ComponentKind.MINUTE, ComponentKind.CHARGING, ComponentKind.IDLE)
_PER_SESSION = (ComponentKind.START, ComponentKind.MINIMUM)


@dataclass(frozen=True)
class _Component:
    kind: ComponentKind
    price: Decimal | None
    """Including VAT. None if unknown."""
    step: int | None
    """Length of the billed blocks in minutes. None if it is no number of whole minutes."""
    days: frozenset[int]
    start: int
    end: int
    valid_from: datetime | None
    valid_until: datetime | None
    from_minute: int
    until_minute: int | None
    is_uncertain: bool
    """Whether there is a condition that cannot be evaluated. The ranges above are then as wide as it allows."""

    @property
    def crosses_midnight(self) -> bool:
        return self.start > self.end

    def covers(self, day: int, minute: int, *, night_belongs_to_evening: bool) -> bool:
        """Whether weekday and time apply. `night_belongs_to_evening` decides which weekday counts after midnight."""
        if not self.crosses_midnight:
            return day in self.days and self.start <= minute < self.end
        if minute >= self.start:
            return day in self.days
        return minute < self.end and ((day - 1) % 7 if night_belongs_to_evening else day) in self.days

    def minutes_of_day(self) -> set[int]:
        if self.crosses_midnight:
            return {*range(self.end), *range(self.start, MINUTES_PER_DAY)}
        return set(range(self.start, self.end))

    def is_narrower_than(self, other: "_Component") -> bool:
        """Whether this applies only at times when `other` applies as well, but not at all of them."""
        mine, others = self.minutes_of_day(), other.minutes_of_day()
        spans = (
            (self.valid_from, self.valid_until, other.valid_from, other.valid_until),
            (self.from_minute, self.until_minute, other.from_minute, other.until_minute),
        )
        return (
            self.days <= other.days
            and mine <= others
            and all(_is_span_within(*span) for span in spans)
            and ((self.days, mine) != (other.days, others) or any(span[:2] != span[2:] for span in spans))
        )


@dataclass(frozen=True)
class _Tariff:
    currency: str
    is_ad_hoc: bool
    is_uncertain: bool
    valid_from: datetime | None
    valid_until: datetime | None
    components: tuple[_Component, ...]


@dataclass(frozen=True)
class _FeeStep:
    kind: ComponentKind
    price: Decimal
    after: int
    step: int = 1


@dataclass(frozen=True)
class _Rate:
    """What applies at one time. Without `energy` the price is unknown."""

    currency: str = ""
    energy: Decimal | None = None
    fees: tuple[_FeeStep, ...] = ()


_UNKNOWN = _Rate()


class _Uncertain(Exception):
    """The price at the examined time cannot be determined."""


type _Week = list[list[tuple[int, int, _Rate | None]]]
"""For each weekday the bands (start, end, rate); a rate of None means that no tariff applies."""


def price_of(point: ChargingPoint, now: datetime, units_per_euro: Mapping[str, Decimal]) -> Tariff | None:
    """The ad-hoc tariff of the point from `now` on, or None if no price is known at any time.

    `units_per_euro` contains the exchange rates as the European Central Bank states them, for
    example 0.93 for CHF if one euro costs 0.93 francs. A price in a currency without rate is unknown.
    """
    if is_excluded(point.source, point.sub_source):
        return None
    zone = ZoneInfo(point.time_zone)
    tariffs = [_prepare(t, point, zone) for t in _usable_tariffs(point)]
    parts: list[_Tariff | _Component] = [*tariffs, *(c for t in tariffs for c in t.components)]
    changes = {moment for part in parts for moment in (part.valid_from, part.valid_until)}
    period_starts = [now, *sorted(m for m in changes if m is not None and m > now)]
    weeks = [_week_at(moment, tariffs, units_per_euro) for moment in period_starts]

    marking = APPROXIMATE_PRICES.get((point.source, point.party or ""))
    if any(t.is_ad_hoc and _is_valid(t, now) for t in tariffs):
        marking = None
    rates = {rate for week in weeks for day in week for *_, rate in day if rate is not None and rate != _UNKNOWN}
    currencies = {rate.currency for rate in rates}
    if len(currencies) != 1:
        return None
    return Tariff(
        currency=currencies.pop(),
        prices=tuple(EnergyPrice(price, window) for price, window in _windows(weeks, period_starts, _energy_prices)),
        fees=tuple(
            Fee(step.kind, step.price, step.after, window, step.step)
            for step, window in _windows(weeks, period_starts, lambda rate: rate.fees)
        ),
        approximate=None if marking is None else marking.approximate,
    )


def _energy_prices(rate: _Rate) -> list[Decimal]:
    return [] if rate.energy is None else [rate.energy]


def _usable_tariffs(point: ChargingPoint) -> list[RawTariff]:
    uses = {TariffUse.AD_HOC, TariffUse.UNSTATED}
    operator = point.source, point.party or ""
    marking = APPROXIMATE_PRICES.get(operator)
    is_regular_in_use = operator in REGULAR_TARIFFS_IN_USE or (
        marking is not None and marking.approximate is Approximate.CARD
    )
    if is_regular_in_use and all(t.use is not TariffUse.AD_HOC for t in point.tariffs):
        uses.add(TariffUse.REGULAR)
    return [t for t in point.tariffs if t.use in uses]


def _prepare(tariff: RawTariff, point: ChargingPoint, zone: ZoneInfo) -> _Tariff:
    unlabelled = reading_of_unlabelled(point.source, point.sub_source, point.party, point.operator)
    components = [
        _prepare_component(c, c.tax or tariff.tax, unlabelled, point.country, zone, applies_always)
        for c in tariff.components
        if (applies_always := _applies_at_every_power(c.conditions, point.power_kw)) is not False
    ]
    start, end = tariff.valid_from, tariff.valid_until
    is_reversed = start is not None and end is not None and start >= end
    return _Tariff(
        currency=tariff.currency,
        is_ad_hoc=tariff.use is TariffUse.AD_HOC,
        is_uncertain=bool(tariff.unsupported) or is_reversed,
        # The later one of two reversed moments is the one after which the tariff has ended in any case.
        valid_from=None if is_reversed else start,
        valid_until=start if is_reversed else end,
        components=tuple(_without_gap(c, components) for c in components),
    )


def _applies_at_every_power(conditions: Conditions, power_kw: float | None) -> bool | None:
    """Whether the component applies at every power up to that of the point. False: at none, None: at some or unknown."""
    low, high = conditions.min_power, conditions.max_power
    if low is None and high is None:
        return True
    if any(limit is not None and not (limit.is_finite() and limit >= 0) for limit in (low, high)):
        return None
    low = low or Decimal(0)
    if high is not None and low >= high or power_kw is None or not 0 < power_kw < float("inf"):
        return None
    if low > power_kw:
        return False
    return True if low == 0 and (high is None or power_kw < high) else None


def _prepare_component(
    component: PriceComponent,
    tax: Tax,
    unlabelled: Tax,
    country: str,
    zone: ZoneInfo,
    applies_at_every_power: bool | None,
) -> _Component:
    conditions = component.conditions
    price = component.price
    if price is not None and price.is_finite() and 0 <= price <= _LARGEST_NUMBER:
        price = including_vat(price, tax, component.vat_percent, country, unlabelled, component.own_vat_percent)
    else:
        price = None
    times = _times_of_day(conditions)
    start, end = times or (0, MINUTES_PER_DAY)
    session = _minutes_of_session(conditions)
    from_minute, until_minute = session or (0, None)
    valid_from, valid_until = conditions.valid_from, conditions.valid_until
    has_validity = valid_from is None or valid_until is None or valid_from < valid_until
    return _Component(
        kind=component.kind,
        price=None if price is None else _rounded(price),
        step=_step(component) if price else 1,
        days=conditions.days,
        start=start,
        end=end,
        valid_from=_start_of(valid_from, zone) if has_validity else None,
        valid_until=_start_of(valid_until, zone) if has_validity else None,
        from_minute=from_minute,
        until_minute=until_minute,
        is_uncertain=(
            bool(conditions.other) or not applies_at_every_power or times is None or session is None or not has_validity
        ),
    )


def _rounded(price: Decimal) -> Decimal:
    """Anything above zero stays above zero, so that no fee disappears."""
    return max(price.quantize(_PRECISION), _PRECISION) if price > 0 else Decimal(0)


def _step(component: PriceComponent) -> int | None:
    seconds = component.step_seconds
    if component.kind not in _PER_MINUTE or seconds is None or 0 <= seconds <= 60:
        return 1
    return int(seconds) // 60 if seconds % 60 == 0 and 0 < seconds <= MINUTES_PER_DAY * 60 else None


def _minutes_of_session(conditions: Conditions) -> tuple[int, int | None] | None:
    """The range of minutes of the session. None if it is empty or cannot be meant."""
    start, end = conditions.from_minute, conditions.until_minute
    if end is not None and end > _MINUTES_PER_YEAR:
        end = None
    return (start, end) if 0 <= start <= _MINUTES_PER_YEAR and (end is None or start < end) else None


def _times_of_day(conditions: Conditions) -> tuple[int, int] | None:
    """Start and end as minutes of the day. None if they are equal, which could mean all day or never."""
    start = 0 if conditions.start is None else _minute_of(conditions.start)
    if conditions.end is None:
        return start, MINUTES_PER_DAY
    end = _minute_of(conditions.end)
    if start == end:
        return (0, MINUTES_PER_DAY) if end == 0 else None
    if end in (0, MINUTES_PER_DAY - 1):
        return start, MINUTES_PER_DAY
    # The end is exclusive, so 19:59:59 stands for 20:00.
    return start, end + 1 if conditions.end.second else end


def _without_gap(component: _Component, all_components: Sequence[_Component]) -> _Component:
    """Moves an end such as 19:59 to 20:00 if the next range of the same kind starts there."""
    next_minute = component.end + 1
    if component.end % 60 != 59 or next_minute == component.start:
        return component
    if not any(c.kind is component.kind and c.start == next_minute for c in all_components):
        return component
    return replace(component, end=next_minute)


def _minute_of(moment: time) -> int:
    return moment.hour * 60 + moment.minute


def _start_of(day: date | None, zone: ZoneInfo) -> datetime | None:
    return None if day is None else datetime.combine(day, time(), zone)


def _is_span_within[T: (int, datetime)](
    start: T | None, end: T | None, outer_start: T | None, outer_end: T | None
) -> bool:
    starts_within = outer_start is None or (start is not None and start >= outer_start)
    ends_within = outer_end is None or (end is not None and end <= outer_end)
    return starts_within and ends_within


def _is_valid(part: _Tariff | _Component, moment: datetime) -> bool:
    return (part.valid_from is None or part.valid_from <= moment) and (
        part.valid_until is None or moment < part.valid_until
    )


def _week_at(moment: datetime, tariffs: Iterable[_Tariff], units_per_euro: Mapping[str, Decimal]) -> _Week:
    """The rates of a week in the period of validity that contains `moment`."""
    valid = [t for t in tariffs if _is_valid(t, moment)]
    # The components are filtered later: an ad-hoc tariff wins even while none of its components is valid.
    chosen = [t for t in valid if t.is_ad_hoc] or valid
    components = [c for t in chosen for c in t.components]
    bounds = sorted({0, MINUTES_PER_DAY} | {c.start for c in components} | {c.end for c in components})

    def rate_at(day: int, minute: int, night_belongs_to_evening: bool) -> _Rate | None:
        rates = set()
        for tariff in chosen:
            if tariff.is_uncertain:
                return _UNKNOWN
            applying = [
                c
                for c in tariff.components
                if _is_valid(c, moment) and c.covers(day, minute, night_belongs_to_evening=night_belongs_to_evening)
            ]
            if applying:
                rates.add(_rate(applying, tariff.currency, units_per_euro))
        if len(rates) > 1:
            return _UNKNOWN
        return rates.pop() if rates else None

    def certain_rate_at(day: int, minute: int) -> _Rate | None:
        # Sources do not say whether the hours after midnight belong to the weekday of the evening.
        rate = rate_at(day, minute, True)
        return rate if rate == rate_at(day, minute, False) else _UNKNOWN

    return [[(start, end, certain_rate_at(day, start)) for start, end in pairwise(bounds)] for day in range(7)]


def _rate(applying: Sequence[_Component], currency: str, units_per_euro: Mapping[str, Decimal]) -> _Rate:
    by_kind: dict[ComponentKind, list[_Component]] = defaultdict(list)
    for component in applying:
        by_kind[component.kind].append(component)
    try:
        energy = _energy_price(by_kind[ComponentKind.ENERGY])
        if not _is_plausible(energy, MIN_EUR_PER_KWH, MAX_EUR_PER_KWH, currency, units_per_euro):
            return _UNKNOWN
        fees: list[_FeeStep] = []
        for kind in _PER_SESSION:
            fees += _fee_per_session(kind, by_kind[kind])
        per_minute = {kind: _steps(by_kind[kind]) for kind in _PER_MINUTE}
        if (
            not per_minute[ComponentKind.MINUTE]
            and per_minute[ComponentKind.CHARGING] == per_minute[ComponentKind.IDLE]
        ):
            # A car is always either charging or not, so equal fees for both are one for the whole session.
            per_minute = {ComponentKind.MINUTE: per_minute[ComponentKind.CHARGING]}
        for kind, steps in per_minute.items():
            fees += (_FeeStep(kind, price, after, step) for after, price, step in steps)
    except _Uncertain:
        return _UNKNOWN
    if not all(_is_plausible(f.price, Decimal(0), MAX_EUR_PER_FEE[f.kind], currency, units_per_euro) for f in fees):
        return _UNKNOWN
    return _Rate(currency, energy, tuple(fees))


def _is_plausible(
    price: Decimal, low: Decimal, high: Decimal, currency: str, units_per_euro: Mapping[str, Decimal]
) -> bool:
    """Whether the price is within the limits, which are in euros."""
    rate = Decimal(1) if currency == "EUR" else units_per_euro.get(currency)
    return rate is not None and low <= price / rate <= high


def _energy_price(components: Sequence[_Component]) -> Decimal:
    """The price per kWh, which must be the same during the whole session."""
    prices = set()
    for after in _changes_during_session(components):
        covering = _at_minute(components, after)
        if not covering:
            raise _Uncertain
        prices.add(_price_and_step(covering)[0])
    if len(prices) != 1:
        raise _Uncertain
    return prices.pop()


def _fee_per_session(kind: ComponentKind, components: Sequence[_Component]) -> list[_FeeStep]:
    if all(c.price == 0 for c in components):
        return []
    if any(c.from_minute > 0 or c.until_minute is not None for c in components):
        raise _Uncertain
    price, _ = _price_and_step(components)
    return [_FeeStep(kind, price, 0)]


def _steps(components: Sequence[_Component]) -> list[tuple[int, Decimal, int]]:
    """The fee per minute as it changes during a session: from which minute, price, length of the billed blocks.

    A step with price 0 ends the one before it.
    """
    if all(c.price == 0 for c in components):
        return []
    components = _without_placeholders(components)
    steps: list[tuple[int, Decimal, int]] = []
    current = (Decimal(0), 1)
    for after in _changes_during_session(components):
        covering = _at_minute(components, after)
        fee = _price_and_step(covering) if covering else (Decimal(0), 1)
        if fee != current:
            steps.append((after, *fee))
            current = fee
    return steps


def _without_placeholders(components: Sequence[_Component]) -> Sequence[_Component]:
    """Ends a fee of 0 without an end where a fee of the same kind starts that is listed after it.

    Some operators list 0 from the start of the session and then the fee from a later minute. By the
    first match of OCPI that fee would never apply, but it is meant. A 0 listed after that fee, from a
    still later minute, stays without effect, as by the first match.
    """
    if any(c.from_minute == 0 and c.price != 0 for c in components):
        return components
    result = list(components)
    for index, zero in enumerate(components):
        if zero.price != 0 or zero.from_minute > 0 or zero.until_minute is not None or zero.is_uncertain:
            continue
        fees = [c for c in components[index + 1 :] if c.price and not c.is_uncertain and _is_at_times_of(c, zero)]
        if not fees:
            continue
        result[index] = replace(zero, until_minute=min(c.from_minute for c in fees))
        for fee in fees:
            after_fee = components[components.index(fee) + 1 :]
            for later in after_fee:
                if (
                    fee.until_minute is None
                    and later.price == 0
                    and later.from_minute > fee.from_minute
                    and _is_at_times_of(later, fee)
                    and later in result
                ):
                    result.remove(later)
    return result


def _is_at_times_of(component: _Component, other: _Component) -> bool:
    """Whether the days, times of day and dates of `component` are all among those of `other`."""
    return (
        component.days <= other.days
        and component.minutes_of_day() <= other.minutes_of_day()
        and _is_span_within(component.valid_from, component.valid_until, other.valid_from, other.valid_until)
    )


def _changes_during_session(components: Iterable[_Component]) -> list[int]:
    return sorted({0} | {m for c in components for m in (c.from_minute, c.until_minute) if m is not None})


def _at_minute(components: Iterable[_Component], minute: int) -> list[_Component]:
    return [c for c in components if c.from_minute <= minute and (c.until_minute is None or minute < c.until_minute)]


def _price_and_step(components: Sequence[_Component]) -> tuple[Decimal, int]:
    """Price and length of the billed blocks of components that apply at the same time.

    If they differ, the first one counts, provided that its conditions are narrower than those of the
    others: it is then an exception to a general price. Otherwise the prices contradict each other.
    """
    first = components[0]
    if any(c.price is None or c.step is None or c.is_uncertain for c in components):
        raise _Uncertain
    if not all((c.price, c.step) == (first.price, first.step) or first.is_narrower_than(c) for c in components):
        raise _Uncertain
    assert first.price is not None and first.step is not None
    return first.price, first.step


def _windows[T](
    weeks: Sequence[_Week], period_starts: Sequence[datetime], items_of: Callable[[_Rate], Iterable[T]]
) -> list[tuple[T, Window]]:
    """Each item with the times at which it applies, in as few windows as possible."""
    # Per item and time range the runs of periods with the same weekdays: [days, first period, last period].
    runs: dict[tuple[T, int, int], list[list[int]]] = defaultdict(list)
    for period, week in enumerate(weeks):
        for key, days in _days_by_range(week, items_of).items():
            previous = runs[key]
            if previous and previous[-1][0] == days and previous[-1][2] == period - 1:
                previous[-1][2] = period
            else:
                previous.append([days, period, period])
    windows = [
        (first, start, end, days, last, item)
        for (item, start, end), item_runs in runs.items()
        for days, first, last in item_runs
    ]
    return [
        (
            item,
            Window(
                days=days,
                start=start,
                end=end,
                valid_from=period_starts[first] if first > 0 else None,
                valid_until=period_starts[last + 1] if last + 1 < len(period_starts) else None,
            ),
        )
        for first, start, end, days, last, item in sorted(windows, key=lambda w: w[:5])
    ]


def _days_by_range[T](week: _Week, items_of: Callable[[_Rate], Iterable[T]]) -> dict[tuple[T, int, int], int]:
    """The weekdays as bits for each item and time range, with adjacent ranges joined."""
    days_by_range: dict[tuple[T, int, int], int] = defaultdict(int)
    for day, bands in enumerate(week):
        open_ranges: dict[T, tuple[int, int]] = {}
        for start, end, rate in bands:
            for item in items_of(rate) if rate else ():
                since, until = open_ranges.get(item, (start, start))
                if until != start:
                    days_by_range[item, since, until] |= 1 << day
                    since = start
                open_ranges[item] = (since, end)
        for item, (since, until) in open_ranges.items():
            days_by_range[item, since, until] |= 1 << day
    return days_by_range
