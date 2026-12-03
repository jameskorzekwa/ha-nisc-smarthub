"""Fetch SmartHub data for the sensors and feed the statistics import."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import SmartHubAuthError, SmartHubClient, SmartHubError
from .const import (
    BACKFILL_DAYS,
    CHUNK_DAYS,
    CONF_ACCOUNT,
    CONF_PRODUCTION_METER,
    CONF_SERVICE_LOCATION,
    CONF_SIGN_IN_HOLD,
    CONF_UTILITY_NAME,
    DOMAIN,
    GRID_IMPORT,
    OVERLAP_DAYS,
    SCREEN_NET_METER_ANALYSIS,
    SCREEN_USAGE_EXPLORER,
    SOLAR_PRODUCTION,
    TIME_FRAME_DAILY,
    TIME_FRAME_INTERVAL,
    UPDATE_INTERVAL,
)
from .models import (
    Balance,
    Bill,
    Point,
    account_balance,
    billing_period_start,
    bucket_sum,
    extract_energy,
    hour_start,
    latest_bill,
    parse_usage,
)
from .statistics import (
    async_import_hourly,
    async_last_statistic_start,
    statistic_id,
)

_LOGGER = logging.getLogger(__name__)

type SmartHubConfigEntry = ConfigEntry[SmartHubCoordinator]

_DEFAULT_INTERVAL = timedelta(minutes=15)


@dataclass(slots=True)
class SmartHubData:
    """What the sensors show."""

    period_start: date | None = None
    period_totals: dict[str, float] = field(default_factory=dict)
    latest_day: date | None = None
    latest_day_totals: dict[str, float] = field(default_factory=dict)
    last_bill: Bill | None = None
    balance: Balance | None = None


class SmartHubCoordinator(DataUpdateCoordinator[SmartHubData]):
    """Poll one service location of a SmartHub portal."""

    config_entry: SmartHubConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: SmartHubConfigEntry, client: SmartHubClient
    ) -> None:
        """Set up the coordinator for a config entry."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.data[CONF_ACCOUNT]}",
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.account: str = entry.data[CONF_ACCOUNT]
        self.service_location: str = entry.data[CONF_SERVICE_LOCATION]
        self.production_meter: str | None = entry.data.get(CONF_PRODUCTION_METER)
        self.utility_name: str = (
            entry.data.get(CONF_UTILITY_NAME) or entry.data[CONF_HOST]
        )
        self.data_through: datetime | None = None
        self._import_task: asyncio.Task[None] | None = None
        self._backfilled = False

    async def _async_fetch_energy(
        self, time_frame: str, start: datetime, end: datetime
    ) -> dict[str, list[Point]]:
        """Fetch one window from both usage screens and map it onto roles."""
        tz = dt_util.get_default_time_zone()
        explorer = parse_usage(
            await self.client.async_poll_usage(
                account=self.account,
                service_location=self.service_location,
                screen=SCREEN_USAGE_EXPLORER,
                time_frame=time_frame,
                start=start,
                end=end,
            ),
            tz,
        )
        net_meter = None
        if any(series.meter.is_net_meter for series in explorer.series):
            net_meter = parse_usage(
                await self.client.async_poll_usage(
                    account=self.account,
                    service_location=self.service_location,
                    screen=SCREEN_NET_METER_ANALYSIS,
                    time_frame=time_frame,
                    start=start,
                    end=end,
                ),
                tz,
            )
        return extract_energy(net_meter, explorer, self.production_meter)

    @callback
    def _async_hold_sign_in(self, err: SmartHubAuthError) -> None:
        """Record that the stored sign-in must not be used again.

        The record is kept in the entry so that it survives a restart: the next
        start then asks the user instead of asking the portal.
        """
        entry = self.config_entry
        if entry.data.get(CONF_SIGN_IN_HOLD) != err.hold:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_SIGN_IN_HOLD: err.hold}
            )

    async def _async_update_data(self) -> SmartHubData:
        if hold := self.config_entry.data.get(CONF_SIGN_IN_HOLD):
            raise ConfigEntryAuthFailed(
                f"The stored sign-in is on hold ({hold}) until it is confirmed"
            )
        try:
            data = await self._async_fetch_summary()
        except SmartHubAuthError as err:
            self._async_hold_sign_in(err)
            raise ConfigEntryAuthFailed(str(err)) from err
        except SmartHubError as err:
            raise UpdateFailed(str(err)) from err

        if self._import_task is None or self._import_task.done():
            self._import_task = self.config_entry.async_create_background_task(
                self.hass,
                self._async_import_statistics(),
                name=f"{DOMAIN} statistics import {self.account}",
            )
        return data

    async def _async_fetch_summary(self) -> SmartHubData:
        """Fetch the billing-period and latest-day figures and the billing state."""
        now = dt_util.now()
        today = now.date()
        user_data = await self.client.async_get_user_data()
        period_began = billing_period_start(
            user_data, self.account, self.service_location
        )
        period_start = (
            dt_util.as_local(period_began).date()
            if period_began is not None
            else today.replace(day=1)
        )
        window_start = dt_util.start_of_local_day(
            min(period_start, today - timedelta(days=2))
        )
        energy = await self._async_fetch_energy(TIME_FRAME_DAILY, window_start, now)
        daily = {
            role: bucket_sum(points, lambda at: dt_util.as_local(at).date())
            for role, points in energy.items()
        }

        data = SmartHubData(period_start=period_start)
        for role, days in daily.items():
            data.period_totals[role] = round(
                sum(value for day, value in days.items() if day >= period_start), 4
            )
        # A day counts once the readings reach its end. Readings arrive hours
        # late, so shortly after midnight yesterday is still incomplete.
        covered_until = min(today, await self._async_covered_until() or today)
        complete_days = [
            day for day in daily.get(GRID_IMPORT, {}) if day < covered_until
        ]
        if complete_days:
            data.latest_day = max(complete_days)
            data.latest_day_totals = {
                role: days[data.latest_day]
                for role, days in daily.items()
                if data.latest_day in days
            }

        try:
            data.last_bill = latest_bill(
                await self.client.async_get_billing_history(self.account)
            )
            data.balance = account_balance(
                await self.client.async_get_customer_overview(), self.account
            )
        except SmartHubAuthError:
            raise
        except SmartHubError as err:
            _LOGGER.debug("Billing data is unavailable: %s", err)
        return data

    async def _async_covered_until(self) -> date | None:
        """Return the local day the imported readings have reached, if known."""
        through = self.data_through
        if through is None:
            last_hour = await async_last_statistic_start(
                self.hass,
                statistic_id(self.account, self.service_location, GRID_IMPORT),
            )
            if last_hour is None:
                return None
            # The last imported hour may itself be incomplete, so count only
            # up to its start.
            through = last_hour
        return dt_util.as_local(through).date()

    async def _async_import_start(self, now: datetime) -> datetime:
        """Return where the next statistics import should begin."""
        last_import = await async_last_statistic_start(
            self.hass, statistic_id(self.account, self.service_location, GRID_IMPORT)
        )
        needs_backfill = last_import is None
        if not needs_backfill and self.production_meter and not self._backfilled:
            needs_backfill = (
                await async_last_statistic_start(
                    self.hass,
                    statistic_id(self.account, self.service_location, SOLAR_PRODUCTION),
                )
                is None
            )
        if needs_backfill:
            self._backfilled = True
            return hour_start(now - timedelta(days=BACKFILL_DAYS))
        assert last_import is not None
        return hour_start(last_import - timedelta(days=OVERLAP_DAYS))

    async def _async_import_statistics(self) -> None:
        """Import interval data that is new since the last import."""
        try:
            now = dt_util.utcnow()
            start = await self._async_import_start(now)
            points: dict[str, dict[datetime, float]] = {}
            chunk_start = start
            while chunk_start < now:
                chunk_end = min(chunk_start + timedelta(days=CHUNK_DAYS), now)
                energy = await self._async_fetch_energy(
                    TIME_FRAME_INTERVAL, chunk_start, chunk_end
                )
                for role, role_points in energy.items():
                    points.setdefault(role, {}).update(role_points)
                chunk_start = chunk_end

            hourly = {
                role: bucket_sum(sorted(role_points.items()), hour_start)
                for role, role_points in points.items()
            }
            await async_import_hourly(
                self.hass,
                account=self.account,
                service_location=self.service_location,
                name_prefix=self.utility_name,
                hourly=hourly,
            )
        except SmartHubAuthError as err:
            _LOGGER.warning("SmartHub statistics import stopped: %s", err)
            self._async_hold_sign_in(err)
            self.config_entry.async_start_reauth(self.hass)
            return
        except SmartHubError as err:
            _LOGGER.warning("SmartHub statistics import failed: %s", err)
            return
        except Exception:
            _LOGGER.exception("Unexpected error importing SmartHub statistics")
            return

        measured = sorted(points.get(GRID_IMPORT, {}))
        if measured:
            interval = _DEFAULT_INTERVAL
            if len(measured) > 1:
                interval = min(measured[-1] - measured[-2], timedelta(hours=1))
            self.data_through = measured[-1] + interval
            self.async_update_listeners()
        _LOGGER.debug(
            "Imported SmartHub statistics from %s: %s",
            start,
            {role: len(hours) for role, hours in hourly.items()},
        )
