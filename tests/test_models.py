"""Tests for turning SmartHub responses into energy series."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.nisc_smarthub.const import (
    ENERGY_COST,
    EXPORT_CREDIT,
    GRID_EXPORT,
    GRID_IMPORT,
    SOLAR_PRODUCTION,
)
from custom_components.nisc_smarthub.models import (
    account_balance,
    billing_period_start,
    bucket_sum,
    extract_energy,
    home_consumption,
    hour_start,
    latest_bill,
    local_ms_to_utc,
    parse_locations,
    parse_usage,
)

from .common import (
    ACCOUNT,
    BILLING_HISTORY,
    CUSTOMER_OVERVIEW,
    LOCATION,
    NET_METER,
    PLAIN_METER,
    PRODUCTION_METER,
    TZ,
    meter,
    usage_entry,
    user_data,
)

NET_ID = f"{NET_METER} - Net"
DELIVERED_ID = f"{NET_METER} - Consumption"
RECEIVED_ID = f"{NET_METER} - Generation"


def ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    """Return a wall-clock time encoded as if it were UTC."""
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp() * 1000)


def test_chart_time_is_local_wall_clock() -> None:
    """A chart timestamp is local time written as UTC, in winter and in summer."""
    assert local_ms_to_utc(ms(2026, 1, 15, 11, 30), TZ) == datetime(
        2026, 1, 15, 18, 30, tzinfo=UTC
    )
    assert local_ms_to_utc(ms(2026, 6, 15, 11, 30), TZ) == datetime(
        2026, 6, 15, 17, 30, tzinfo=UTC
    )


def test_chart_time_across_daylight_saving_changes() -> None:
    """The skipped spring hour leaves no gap in UTC, and autumn stays ordered."""
    before = local_ms_to_utc(ms(2026, 3, 8, 1, 45), TZ)
    after = local_ms_to_utc(ms(2026, 3, 8, 3, 0), TZ)
    assert after - before == timedelta(minutes=15)

    autumn = [
        local_ms_to_utc(ms(2026, 11, 1, hour, minute), TZ)
        for hour in (0, 1, 2)
        for minute in (0, 15, 30, 45)
    ]
    assert autumn == sorted(autumn)
    assert len(set(autumn)) == len(autumn)


def net_meter_response(points: dict[str, list[tuple[int, float | None]]]):
    """Build a Net Meter Analysis payload."""
    return {
        "ELECTRIC": [
            usage_entry(
                "USAGE",
                [
                    meter(NET_METER, 1, "FORWARD", net=True, series_id=DELIVERED_ID),
                    meter(NET_METER, 2, "REVERSE", net=True, series_id=RECEIVED_ID),
                    meter(NET_METER, 3, "NET", net=True, series_id=NET_ID),
                ],
                points,
            )
        ]
    }


def explorer_response(
    net: list[tuple[int, float | None]],
    production: list[tuple[int, float | None]],
    cost: list[tuple[int, float | None]],
):
    """Build a Usage Explorer payload for a net meter and a production meter."""
    net_meter = meter(NET_METER, 3, "NET", net=True, series_id=NET_ID)
    production_meter = meter(
        PRODUCTION_METER, 1, "FORWARD", net=False, series_id=PRODUCTION_METER
    )
    return {
        "ELECTRIC": [
            usage_entry(
                "USAGE",
                [net_meter, production_meter],
                {PRODUCTION_METER: production, NET_ID: net},
            ),
            usage_entry("COST", [net_meter], {NET_ID: cost}),
        ]
    }


T0 = ms(2026, 6, 15, 12, 0)
T1 = ms(2026, 6, 15, 12, 15)
AT0 = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)
AT1 = datetime(2026, 6, 15, 18, 15, tzinfo=UTC)


def test_parse_usage_matches_series_to_meters() -> None:
    """Series are tied to their meter; the combined series and gaps are dropped."""
    parsed = parse_usage(
        explorer_response(
            net=[(T0, 0.5), (T1, None)],
            production=[(T0, 0.25)],
            cost=[(T0, 0.05)],
        ),
        TZ,
    )

    assert [
        (s.kind, s.meter.number, s.meter.flow_direction) for s in parsed.series
    ] == [
        ("USAGE", PRODUCTION_METER, "FORWARD"),
        ("USAGE", NET_METER, "NET"),
        ("COST", NET_METER, "NET"),
    ]
    net = parsed.first("USAGE", flows={"NET"})
    assert net is not None
    assert net.meter.is_net_meter
    assert net.points == ((AT0, 0.5),)
    assert parse_usage(None, TZ).series == ()
    assert parse_usage({}, TZ).series == ()


def test_production_candidates_need_a_net_meter() -> None:
    """Only a second meter beside a net meter can be a production meter."""
    net_account = parse_usage(explorer_response([(T0, 1.0)], [(T0, 0.2)], []), TZ)
    assert net_account.production_candidates() == [PRODUCTION_METER]

    plain = meter(PLAIN_METER, 1, "FORWARD", net=False, series_id=PLAIN_METER)
    plain_account = parse_usage(
        {"ELECTRIC": [usage_entry("USAGE", [plain], {PLAIN_METER: [(T0, 1.0)]})]}, TZ
    )
    assert plain_account.production_candidates() == []


def test_extract_energy_for_net_metered_solar_home() -> None:
    """Import and export come from the net meter's own channels."""
    net_meter = parse_usage(
        net_meter_response(
            {
                DELIVERED_ID: [(T0, 0.30), (T1, 0.0)],
                RECEIVED_ID: [(T0, 0.0), (T1, -0.40)],
                NET_ID: [(T0, 0.30), (T1, -0.40)],
            }
        ),
        TZ,
    )
    explorer = parse_usage(
        explorer_response(
            net=[(T0, 0.30), (T1, -0.40)],
            production=[(T0, 0.10), (T1, 0.75)],
            cost=[(T0, 0.03), (T1, -0.04)],
        ),
        TZ,
    )

    energy = extract_energy(net_meter, explorer, PRODUCTION_METER)

    assert energy == {
        GRID_IMPORT: [(AT0, 0.30), (AT1, 0.0)],
        GRID_EXPORT: [(AT0, 0.0), (AT1, 0.40)],
        SOLAR_PRODUCTION: [(AT0, 0.10), (AT1, 0.75)],
        ENERGY_COST: [(AT0, 0.03), (AT1, 0.0)],
        EXPORT_CREDIT: [(AT0, 0.0), (AT1, 0.04)],
    }
    assert SOLAR_PRODUCTION not in extract_energy(net_meter, explorer, None)


def test_extract_energy_falls_back_to_the_net_series() -> None:
    """Without separate channels, the sign of the net reading splits the flow."""
    explorer = parse_usage(
        {
            "ELECTRIC": [
                usage_entry(
                    "USAGE",
                    [meter(NET_METER, 3, "NET", net=True, series_id=NET_ID)],
                    {NET_ID: [(T0, 0.30), (T1, -0.40)]},
                )
            ]
        },
        TZ,
    )

    for net_meter in (None, parse_usage({}, TZ)):
        assert extract_energy(net_meter, explorer, None) == {
            GRID_IMPORT: [(AT0, 0.30), (AT1, 0.0)],
            GRID_EXPORT: [(AT0, 0.0), (AT1, 0.40)],
        }


def test_extract_energy_for_an_account_without_net_metering() -> None:
    """A single ordinary meter is grid import, with a cost and nothing else."""
    plain = meter(PLAIN_METER, 1, "FORWARD", net=False, series_id=PLAIN_METER)
    explorer = parse_usage(
        {
            "ELECTRIC": [
                usage_entry("USAGE", [plain], {PLAIN_METER: [(T0, 0.5)]}),
                usage_entry("COST", [plain], {PLAIN_METER: [(T0, 0.06)]}),
            ]
        },
        TZ,
    )

    assert extract_energy(None, explorer, None) == {
        GRID_IMPORT: [(AT0, 0.5)],
        ENERGY_COST: [(AT0, 0.06)],
    }


def test_bucket_sum_adds_intervals_into_hours() -> None:
    """Four 15-minute readings become one hourly total."""
    start = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)
    points = [(start + timedelta(minutes=15 * n), 0.1) for n in range(6)]

    assert bucket_sum(points, hour_start) == {
        start: 0.4,
        start + timedelta(hours=1): 0.2,
    }


def test_home_consumption() -> None:
    """Home use is what came from the grid plus the solar that stayed home."""
    assert home_consumption(20.8, 6.4, 9.6) == 24.0
    assert home_consumption(5.0, None, 1.0) == 6.0
    assert home_consumption(5.0, 1.0, None) is None
    assert home_consumption(None, 1.0, 2.0) is None


def test_parse_locations_keeps_active_electric_locations() -> None:
    """Inactive accounts and non-electric locations are left out."""
    data = user_data(locations=(LOCATION, "555"))
    data[1]["serviceLocationToIndustries"]["555"] = ["WATER"]

    locations = parse_locations(data)

    assert [(loc.account, loc.service_location) for loc in locations] == [
        (ACCOUNT, LOCATION)
    ]
    assert locations[0].address == "100 Example Way"


def test_billing_period_start() -> None:
    """The period starts at the last billed meter read of the location."""
    began = datetime(2026, 6, 10, 6, tzinfo=UTC)
    data = user_data(period_start=began)

    assert billing_period_start(data, ACCOUNT, LOCATION) == began
    assert billing_period_start(data, ACCOUNT, "other") is None
    assert billing_period_start(user_data(), ACCOUNT, LOCATION) is None


def test_latest_bill_and_balance() -> None:
    """The newest bill and the balance of the right customer are picked."""
    bill = latest_bill(BILLING_HISTORY)
    assert bill is not None
    assert bill.amount == 123.45
    assert bill.period == "Jun 2026"
    assert bill.billed_at == datetime(2026, 6, 2, tzinfo=UTC)
    assert latest_bill([]) is None

    balance = account_balance(CUSTOMER_OVERVIEW, ACCOUNT)
    assert balance is not None
    assert balance.amount == 42.0
    assert balance.due == datetime(2026, 6, 25, 6, tzinfo=UTC)
    assert account_balance(CUSTOMER_OVERVIEW, "00000000") is None


def test_time_zone_is_not_hard_coded() -> None:
    """The same chart value lands at a different instant in another zone."""
    eastern = ZoneInfo("America/New_York")
    assert local_ms_to_utc(T0, eastern) == datetime(2026, 6, 15, 16, 0, tzinfo=UTC)
