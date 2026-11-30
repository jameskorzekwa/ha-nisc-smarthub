"""Write SmartHub energy data into Home Assistant long-term statistics.

Utility data arrives hours late, so it cannot be recorded through sensor
states. It is imported as external statistics dated at the hour the energy was
actually used, which is what the Energy dashboard reads.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify
from homeassistant.util.unit_conversion import EnergyConverter

from .const import (
    DOMAIN,
    ENERGY_COST,
    ENERGY_ROLES,
    EXPORT_CREDIT,
    GRID_EXPORT,
    GRID_IMPORT,
    SOLAR_PRODUCTION,
)

ROLE_NAMES = {
    GRID_IMPORT: "grid import",
    GRID_EXPORT: "grid export",
    SOLAR_PRODUCTION: "solar production",
    ENERGY_COST: "energy cost",
    EXPORT_CREDIT: "export credit",
}

_EPOCH = datetime(1970, 1, 1, tzinfo=dt_util.UTC)
_HOUR = timedelta(hours=1)


def statistic_id(account: str, service_location: str, role: str) -> str:
    """Return the external statistic id of one role of one service location."""
    return f"{DOMAIN}:{slugify(str(account))}_{slugify(str(service_location))}_{role}"


async def async_last_statistic_start(
    hass: HomeAssistant, stat_id: str
) -> datetime | None:
    """Return the start of the newest imported hour, or None if there is none."""
    rows = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, stat_id, True, {"sum"}
    )
    if not rows.get(stat_id):
        return None
    return dt_util.utc_from_timestamp(rows[stat_id][0]["start"])


async def _async_sum_before(
    hass: HomeAssistant, stat_id: str, before: datetime
) -> float:
    """Return the running total of the newest hour that starts before ``before``."""
    for window_start in (before - _HOUR, _EPOCH):
        rows = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            window_start,
            before,
            {stat_id},
            "hour",
            None,
            {"sum"},
        )
        if rows.get(stat_id):
            return float(rows[stat_id][-1].get("sum") or 0.0)
    return 0.0


async def async_import_hourly(
    hass: HomeAssistant,
    *,
    account: str,
    service_location: str,
    name_prefix: str,
    hourly: Mapping[str, Mapping[datetime, float]],
) -> None:
    """Import hourly totals per role, continuing each role's running total.

    Hours that were imported before are overwritten, so re-importing a recent
    window picks up late readings and hours that were incomplete last time.
    """
    for role, hours in hourly.items():
        if not hours:
            continue
        stat_id = statistic_id(account, service_location, role)
        ordered = sorted(hours)
        total = await _async_sum_before(hass, stat_id, ordered[0])
        rows: list[StatisticData] = []
        for hour in ordered:
            total = round(total + hours[hour], 4)
            rows.append(StatisticData(start=hour, state=hours[hour], sum=total))

        is_energy = role in ENERGY_ROLES
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{name_prefix} {ROLE_NAMES[role]}",
            source=DOMAIN,
            statistic_id=stat_id,
            unit_class=EnergyConverter.UNIT_CLASS if is_energy else None,
            unit_of_measurement=(
                UnitOfEnergy.KILO_WATT_HOUR if is_energy else hass.config.currency
            ),
        )
        async_add_external_statistics(hass, metadata, rows)
