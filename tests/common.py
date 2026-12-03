"""Synthetic SmartHub data and a stand-in portal for tests.

Every account number, meter number, name and address here is made up.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from custom_components.nisc_smarthub.api import LoginPolicy, SmartHubError
from custom_components.nisc_smarthub.const import (
    SCREEN_NET_METER_ANALYSIS,
    TIME_FRAME_DAILY,
)

TZ_NAME = "America/Denver"
TZ = ZoneInfo(TZ_NAME)

HOST = "example.smarthub.coop"
USERNAME = "user@example.com"
PASSWORD = "correct horse"
ACCOUNT = "12345678"
LOCATION = "7654321"
NET_METER = "NET0001"
PRODUCTION_METER = "PROD0001"
PLAIN_METER = "MTR0001"
UTILITY_NAME = "Example Electric Cooperative"

INTERVAL = timedelta(minutes=15)


def wall_ms(at: datetime) -> int:
    """Encode an instant the way SmartHub charts do: local wall time as UTC."""
    local = at.astimezone(TZ).replace(tzinfo=UTC)
    return int(local.timestamp() * 1000)


def local(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    """Return an aware datetime in the test time zone."""
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


def meter(
    number: str, channel: int, flow: str, *, net: bool, series_id: str
) -> dict[str, Any]:
    """Build a meter description."""
    return {
        "meterNumber": number,
        "channel": channel,
        "flowDirection": flow,
        "isNetMeter": net,
        "seriesId": series_id,
    }


def usage_entry(
    kind: str,
    meters: list[dict[str, Any]],
    series: dict[str, list[tuple[int, float | None]]],
) -> dict[str, Any]:
    """Build one entry of a usage response."""
    return {
        "type": kind,
        "meters": meters,
        "series": [
            {"name": name, "data": [{"x": x, "y": y} for x, y in points]}
            for name, points in series.items()
        ],
        # The portal also sends a combined series that belongs to no meter.
        "baseSeries": {"name": "BASE_SERIES", "data": [{"x": 0, "y": 1.0}]},
    }


def user_data(
    *,
    period_start: datetime | None = None,
    locations: tuple[str, ...] = (LOCATION,),
) -> list[dict[str, Any]]:
    """Build a user-data response for one account."""
    summaries = {
        location: {
            "address": {"addr1": "100 EXAMPLE WAY", "city": "ANYTOWN"},
            "lastBillPresReadDtTm": (
                int(period_start.timestamp() * 1000) if period_start else None
            ),
        }
        for location in locations
    }
    return [
        {
            "account": "99999999",
            "inactive": True,
            "serviceLocationToIndustries": {"1": ["ELECTRIC"]},
        },
        {
            "account": ACCOUNT,
            "inactive": False,
            "address": "100 EXAMPLE WAY, ANYTOWN, CO 80000",
            "primaryServiceLocationId": locations[0] if locations else None,
            "serviceLocationIdToServiceLocationSummary": summaries,
            "serviceLocationToIndustries": {
                location: ["ELECTRIC"] for location in locations
            },
        },
    ]


BILLING_HISTORY = [
    {
        "billingDateTimestamp": int(
            datetime(2026, 5, 3, tzinfo=UTC).timestamp() * 1000
        ),
        "adjustedBillAmount": 90.5,
        "billPeriod": {"year": 2026, "month": "May"},
    },
    {
        "billingDateTimestamp": int(
            datetime(2026, 6, 2, tzinfo=UTC).timestamp() * 1000
        ),
        "adjustedBillAmount": 123.45,
        "totalCurrentCharge": 120.0,
        "billPeriod": {"year": 2026, "month": "Jun"},
    },
]

CUSTOMER_OVERVIEW = [
    {"accountNumbers": ["11111111"], "totalBalance": 5.0},
    {
        "accountNumbers": [ACCOUNT],
        "totalBalance": 42.0,
        "hasDueOn": True,
        "dueOn": int(datetime(2026, 6, 25, 6, tzinfo=UTC).timestamp() * 1000),
    },
]


class FakePortal:
    """Stand-in for SmartHubClient that generates predictable meter data.

    Between 10:00 and 14:00 local time every 15 minutes the home imports 0.05,
    exports 0.40 and produces 0.60 kWh; at other times it imports 0.25 kWh.
    Energy costs 0.10 per net kWh. A full day therefore has 20.8 kWh imported,
    6.4 exported, 9.6 produced and a net cost of 1.44.
    """

    def __init__(
        self,
        *,
        data_start: datetime,
        data_end: datetime,
        period_start: datetime | None = None,
        net_metered: bool = True,
    ) -> None:
        """Create a portal holding data for ``data_start`` up to ``data_end``."""
        self.host = HOST
        self.data_start = data_start
        self.data_end = data_end
        self.period_start = period_start
        self.net_metered = net_metered
        self.locations: tuple[str, ...] = (LOCATION,)
        self.import_scale = 1.0
        self.login_error: Exception | None = None
        self.usage_error: Exception | None = None
        self.interval_error: Exception | None = None
        self.billing_error: Exception | None = None
        self.utility_name: str | None = UTILITY_NAME
        self.two_factor_required = False
        self.login_policy: LoginPolicy | None = None
        self.policy_error: Exception | None = None
        # (host, email, password) of every client the integration created.
        self.created: list[tuple[str, str, str]] = []
        self.logins = 0
        self.usage_calls: list[tuple[str, str, datetime, datetime]] = []

    @property
    def sign_in_clients(self) -> list[tuple[str, str, str]]:
        """Return the clients that were given a password and so could sign in.

        The sign-in dialogs also create a client without one, only to look up
        the portal's lockout rule.
        """
        return [created for created in self.created if created[2]]

    def interval(self, at: datetime) -> dict[str, float]:
        """Return the energy flows of the 15 minutes starting at ``at``."""
        sunny = self.net_metered and 10 <= at.astimezone(TZ).hour < 14
        delivered = (0.05 if sunny else 0.25) * self.import_scale
        received = -0.40 if sunny else 0.0
        return {
            "delivered": delivered,
            "received": received,
            "net": delivered + received,
            "production": 0.60 if sunny else 0.0,
            "cost": round(0.10 * (delivered + received), 6),
        }

    def _intervals(self, start: datetime, end: datetime) -> list[datetime]:
        first = max(start, self.data_start)
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        steps = -((first - epoch) // -INTERVAL)  # ceil to a 15-minute boundary
        at = epoch + steps * INTERVAL
        result = []
        while at < min(end, self.data_end):
            result.append(at)
            at += INTERVAL
        return result

    def _points(
        self, time_frame: str, start: datetime, end: datetime
    ) -> dict[str, list[tuple[int, float]]]:
        keys = ("delivered", "received", "net", "production", "cost")
        if time_frame != TIME_FRAME_DAILY:
            intervals = self._intervals(start, end)
            return {
                key: [(wall_ms(at), self.interval(at)[key]) for at in intervals]
                for key in keys
            }
        days: dict[date, dict[str, float]] = {}
        for at in self._intervals(start, end):
            totals = days.setdefault(at.astimezone(TZ).date(), dict.fromkeys(keys, 0.0))
            for key in keys:
                totals[key] += self.interval(at)[key]
        return {
            key: [
                (
                    wall_ms(datetime(day.year, day.month, day.day, tzinfo=TZ)),
                    round(totals[key], 6),
                )
                for day, totals in days.items()
            ]
            for key in keys
        }

    async def async_login(self) -> None:
        """Sign in."""
        self.logins += 1
        if self.login_error is not None:
            raise self.login_error

    async def async_requires_two_factor(self) -> bool:
        """Say whether the login needs a two-factor code."""
        return self.two_factor_required

    async def async_get_login_policy(self) -> LoginPolicy | None:
        """Return the portal's rule for refused sign-ins."""
        if self.policy_error is not None:
            raise self.policy_error
        return self.login_policy

    async def async_get_user_data(self) -> list[dict[str, Any]]:
        """Return the user's accounts."""
        return user_data(period_start=self.period_start, locations=self.locations)

    async def async_get_utility_name(self) -> str | None:
        """Return the utility's name."""
        return self.utility_name

    async def async_get_billing_history(self, account: str) -> list[dict[str, Any]]:
        """Return the bills."""
        if self.billing_error is not None:
            raise self.billing_error
        return BILLING_HISTORY

    async def async_get_customer_overview(self) -> list[dict[str, Any]]:
        """Return the balances."""
        return CUSTOMER_OVERVIEW

    async def async_poll_usage(
        self,
        *,
        account: str,
        service_location: str,
        screen: str,
        time_frame: str,
        start: datetime,
        end: datetime,
    ) -> dict[str, Any]:
        """Return usage data for a window."""
        self.usage_calls.append((screen, time_frame, start, end))
        if self.usage_error is not None:
            raise self.usage_error
        if self.interval_error is not None and time_frame != TIME_FRAME_DAILY:
            raise self.interval_error
        if account != ACCOUNT or service_location not in self.locations:
            raise SmartHubError("unknown account")
        points = self._points(time_frame, start, end)

        if not self.net_metered:
            plain = meter(PLAIN_METER, 1, "FORWARD", net=False, series_id=PLAIN_METER)
            if screen == SCREEN_NET_METER_ANALYSIS:
                return {}
            return {
                "ELECTRIC": [
                    usage_entry("USAGE", [plain], {PLAIN_METER: points["delivered"]}),
                    usage_entry("COST", [plain], {PLAIN_METER: points["cost"]}),
                ]
            }

        net_id = f"{NET_METER} - Net"
        net = meter(NET_METER, 3, "NET", net=True, series_id=net_id)
        if screen == SCREEN_NET_METER_ANALYSIS:
            delivered_id = f"{NET_METER} - Consumption"
            received_id = f"{NET_METER} - Generation"
            return {
                "ELECTRIC": [
                    usage_entry(
                        "USAGE",
                        [
                            meter(
                                NET_METER,
                                1,
                                "FORWARD",
                                net=True,
                                series_id=delivered_id,
                            ),
                            meter(
                                NET_METER, 2, "REVERSE", net=True, series_id=received_id
                            ),
                            net,
                        ],
                        {
                            delivered_id: points["delivered"],
                            received_id: points["received"],
                            net_id: points["net"],
                        },
                    )
                ]
            }
        production = meter(
            PRODUCTION_METER, 1, "FORWARD", net=False, series_id=PRODUCTION_METER
        )
        return {
            "ELECTRIC": [
                usage_entry(
                    "USAGE",
                    [net, production],
                    {PRODUCTION_METER: points["production"], net_id: points["net"]},
                ),
                usage_entry("COST", [net], {net_id: points["cost"]}),
                usage_entry(
                    "DEMAND",
                    [production],
                    {PRODUCTION_METER: [(wall_ms(self.data_start), 2.5)]},
                ),
            ]
        }
