"""Turn SmartHub usage responses into energy series.

Nothing in this module talks to Home Assistant or the network, so it can be
tested on its own.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from .const import (
    ENERGY_COST,
    EXPORT_CREDIT,
    GRID_EXPORT,
    GRID_IMPORT,
    SOLAR_PRODUCTION,
)

KIND_USAGE = "USAGE"
KIND_COST = "COST"

FLOW_FORWARD = "FORWARD"
FLOW_TOTAL = "TOTAL"
FLOW_REVERSE = "REVERSE"
FLOW_RETURN = "RETURN"
FLOW_NET = "NET"

FLOWS_DELIVERED = frozenset({FLOW_FORWARD, FLOW_TOTAL})
FLOWS_RECEIVED = frozenset({FLOW_REVERSE, FLOW_RETURN})

_EPOCH = datetime(1970, 1, 1)

type Point = tuple[datetime, float]


def local_ms_to_utc(value: float, tz: tzinfo) -> datetime:
    """Convert a SmartHub chart timestamp to an aware UTC datetime.

    Chart points carry the utility's local wall-clock time written as if it
    were UTC: 11:30 Mountain time arrives as the epoch value of 11:30 UTC.
    """
    naive = _EPOCH + timedelta(milliseconds=int(value))
    return naive.replace(tzinfo=tz).astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Meter:
    """One meter channel as SmartHub describes it."""

    number: str
    channel: int | None
    flow_direction: str
    is_net_meter: bool
    series_id: str


@dataclass(frozen=True, slots=True)
class Series:
    """The points of one meter channel for one kind of data."""

    kind: str
    meter: Meter
    points: tuple[Point, ...]


@dataclass(frozen=True, slots=True)
class UsageResponse:
    """Every series in one usage response."""

    series: tuple[Series, ...] = ()

    def first(
        self,
        kind: str,
        *,
        flows: Iterable[str] | None = None,
        number: str | None = None,
        exclude_number: str | None = None,
    ) -> Series | None:
        """Return the first series matching the filters."""
        wanted = None if flows is None else frozenset(flows)
        for series in self.series:
            meter = series.meter
            if series.kind != kind:
                continue
            if wanted is not None and meter.flow_direction not in wanted:
                continue
            if number is not None and meter.number != number:
                continue
            if exclude_number is not None and meter.number == exclude_number:
                continue
            return series
        return None

    def production_candidates(self) -> list[str]:
        """Return meters that could be a solar production meter.

        A production meter is a second, ordinary delivered-energy meter at a
        service location that also has a net meter.
        """
        usage = [s.meter for s in self.series if s.kind == KIND_USAGE]
        if not any(meter.is_net_meter for meter in usage):
            return []
        candidates: list[str] = []
        for meter in usage:
            if (
                not meter.is_net_meter
                and meter.flow_direction in FLOWS_DELIVERED
                and meter.number not in candidates
            ):
                candidates.append(meter.number)
        return candidates


def _parse_meter(raw: Mapping[str, Any]) -> Meter:
    channel = raw.get("channel")
    return Meter(
        number=str(raw.get("meterNumber") or ""),
        channel=channel if isinstance(channel, int) else None,
        flow_direction=str(raw.get("flowDirection") or FLOW_FORWARD).upper(),
        is_net_meter=bool(raw.get("isNetMeter")),
        series_id=str(raw.get("seriesId") or ""),
    )


def parse_usage(data: Mapping[str, Any] | None, tz: tzinfo) -> UsageResponse:
    """Parse the ``data`` object of a completed usage poll."""
    parsed: list[Series] = []
    for entry in (data or {}).get("ELECTRIC") or []:
        kind = str(entry.get("type") or "")
        meters = {
            meter.series_id: meter
            for meter in map(_parse_meter, entry.get("meters") or [])
            if meter.series_id
        }
        for raw in entry.get("series") or []:
            meter = meters.get(str(raw.get("name") or ""))
            if meter is None:
                continue
            points = tuple(
                (local_ms_to_utc(point["x"], tz), float(point["y"]))
                for point in raw.get("data") or []
                if point.get("x") is not None and point.get("y") is not None
            )
            parsed.append(Series(kind=kind, meter=meter, points=points))
    return UsageResponse(tuple(parsed))


def extract_energy(
    net_meter: UsageResponse | None,
    explorer: UsageResponse,
    production_meter: str | None,
) -> dict[str, list[Point]]:
    """Map the series of both screens onto energy roles.

    ``net_meter`` is the Net Meter Analysis response, which reports energy
    delivered to and received from the grid on separate channels. When it has
    nothing (an account without a net meter), the Usage Explorer series are
    used instead. A role is only present when a source series exists.
    """
    result: dict[str, list[Point]] = {}

    delivered = received = None
    if net_meter is not None:
        delivered = net_meter.first(KIND_USAGE, flows=FLOWS_DELIVERED)
        received = net_meter.first(KIND_USAGE, flows=FLOWS_RECEIVED)

    if delivered is None and received is None:
        net = explorer.first(KIND_USAGE, flows={FLOW_NET})
        if net is not None:
            result[GRID_IMPORT] = [(at, max(value, 0.0)) for at, value in net.points]
            result[GRID_EXPORT] = [(at, max(-value, 0.0)) for at, value in net.points]
        else:
            delivered = explorer.first(
                KIND_USAGE, flows=FLOWS_DELIVERED, exclude_number=production_meter
            )
            received = explorer.first(
                KIND_USAGE, flows=FLOWS_RECEIVED, exclude_number=production_meter
            )

    if delivered is not None:
        result[GRID_IMPORT] = [(at, max(value, 0.0)) for at, value in delivered.points]
    if received is not None:
        result[GRID_EXPORT] = [(at, abs(value)) for at, value in received.points]

    if production_meter:
        production = explorer.first(
            KIND_USAGE, flows=FLOWS_DELIVERED, number=production_meter
        )
        if production is not None:
            result[SOLAR_PRODUCTION] = [
                (at, max(value, 0.0)) for at, value in production.points
            ]

    cost = explorer.first(
        KIND_COST, flows={FLOW_NET}, exclude_number=production_meter
    ) or explorer.first(KIND_COST, exclude_number=production_meter)
    if cost is not None:
        result[ENERGY_COST] = [(at, max(value, 0.0)) for at, value in cost.points]
        if GRID_EXPORT in result:
            result[EXPORT_CREDIT] = [
                (at, max(-value, 0.0)) for at, value in cost.points
            ]

    return result


def hour_start(at: datetime) -> datetime:
    """Return the start of the hour containing ``at``."""
    return at.replace(minute=0, second=0, microsecond=0)


def bucket_sum[K: Hashable](
    points: Iterable[Point], key: Callable[[datetime], K]
) -> dict[K, float]:
    """Sum point values per bucket, keeping first-seen bucket order."""
    totals: dict[K, float] = {}
    for at, value in points:
        bucket = key(at)
        totals[bucket] = totals.get(bucket, 0.0) + value
    return {bucket: round(total, 4) for bucket, total in totals.items()}


def home_consumption(
    grid_import: float | None, grid_export: float | None, solar: float | None
) -> float | None:
    """Energy used in the home: grid import plus the solar that was not exported."""
    if grid_import is None or solar is None:
        return None
    return round(grid_import - (grid_export or 0.0) + solar, 4)


@dataclass(frozen=True, slots=True)
class ServiceLocation:
    """An active electric service location of the signed-in user."""

    account: str
    service_location: str
    address: str


def _format_address(raw: Any) -> str:
    if isinstance(raw, str):
        return raw.split(",", 1)[0].strip().title()
    if isinstance(raw, Mapping):
        return str(raw.get("addr1") or "").strip().title()
    return ""


def parse_locations(user_data: Iterable[Mapping[str, Any]]) -> list[ServiceLocation]:
    """Return the active electric service locations in a user-data response."""
    locations: list[ServiceLocation] = []
    for entry in user_data:
        if entry.get("inactive"):
            continue
        account = str(entry.get("account") or "")
        if not account:
            continue
        summaries = entry.get("serviceLocationIdToServiceLocationSummary") or {}
        industries = entry.get("serviceLocationToIndustries") or {}
        location_ids = list(industries) or list(summaries)
        if not location_ids and entry.get("primaryServiceLocationId"):
            location_ids = [entry["primaryServiceLocationId"]]
        for location_id in location_ids:
            listed = industries.get(location_id)
            if listed and "ELECTRIC" not in listed:
                continue
            summary = summaries.get(location_id) or {}
            address = _format_address(summary.get("address")) or _format_address(
                entry.get("address")
            )
            locations.append(
                ServiceLocation(
                    account=account,
                    service_location=str(location_id),
                    address=address,
                )
            )
    return locations


def billing_period_start(
    user_data: Iterable[Mapping[str, Any]], account: str, service_location: str
) -> datetime | None:
    """Return when the current billing period began: the last billed meter read."""
    for entry in user_data:
        if str(entry.get("account") or "") != account:
            continue
        summaries = entry.get("serviceLocationIdToServiceLocationSummary") or {}
        read = (summaries.get(service_location) or {}).get("lastBillPresReadDtTm")
        if isinstance(read, int | float) and read > 0:
            return datetime.fromtimestamp(read / 1000, tz=UTC)
    return None


@dataclass(frozen=True, slots=True)
class Bill:
    """The most recent bill of an account."""

    amount: float
    billed_at: datetime | None
    period: str | None


def latest_bill(history: Iterable[Mapping[str, Any]]) -> Bill | None:
    """Return the newest bill in a billing history response."""
    newest: Mapping[str, Any] | None = None
    for bill in history:
        stamp = bill.get("billingDateTimestamp")
        if not isinstance(stamp, int | float):
            continue
        if newest is None or stamp > newest["billingDateTimestamp"]:
            newest = bill
    if newest is None:
        return None
    amount = newest.get("adjustedBillAmount")
    if not isinstance(amount, int | float):
        amount = newest.get("totalCurrentCharge")
    if not isinstance(amount, int | float):
        return None
    period = newest.get("billPeriod") or {}
    label = None
    if period.get("month") and period.get("year"):
        label = f"{period['month']} {period['year']}"
    return Bill(
        amount=float(amount),
        billed_at=datetime.fromtimestamp(newest["billingDateTimestamp"] / 1000, tz=UTC),
        period=label,
    )


@dataclass(frozen=True, slots=True)
class Balance:
    """What an account currently owes."""

    amount: float
    due: datetime | None


def account_balance(
    overview: Iterable[Mapping[str, Any]], account: str
) -> Balance | None:
    """Return the balance of the customer that owns ``account``."""
    for customer in overview:
        if account not in [
            str(number) for number in customer.get("accountNumbers") or []
        ]:
            continue
        amount = customer.get("totalBalance")
        if not isinstance(amount, int | float):
            return None
        due = customer.get("dueOn") if customer.get("hasDueOn") else None
        return Balance(
            amount=float(amount),
            due=(
                datetime.fromtimestamp(due / 1000, tz=UTC)
                if isinstance(due, int | float)
                else None
            ),
        )
    return None
