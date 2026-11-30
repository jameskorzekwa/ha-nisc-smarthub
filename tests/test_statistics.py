"""Tests for importing interval data into long-term statistics."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    list_statistic_ids,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.nisc_smarthub.api import SmartHubError
from custom_components.nisc_smarthub.const import (
    CONF_PRODUCTION_METER,
    ENERGY_COST,
    EXPORT_CREDIT,
    GRID_EXPORT,
    GRID_IMPORT,
    SOLAR_PRODUCTION,
)
from custom_components.nisc_smarthub.statistics import statistic_id

from .common import ACCOUNT, LOCATION, PRODUCTION_METER, FakePortal
from .conftest import DATA_START, NOW, settle, setup_entry

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ALL_ROLES = (GRID_IMPORT, GRID_EXPORT, SOLAR_PRODUCTION, ENERGY_COST, EXPORT_CREDIT)

# Local midnight on 7 June, when the portal's data begins.
FIRST_HOUR = datetime(2026, 6, 7, 6, tzinfo=UTC)
# 10:00 Mountain daylight time, the first sunny hour.
SUNNY_HOUR = datetime(2026, 6, 7, 16, tzinfo=UTC)
# The portal's data ends at 13:30 UTC, half way through this hour.
LAST_HOUR = datetime(2026, 6, 17, 13, tzinfo=UTC)


def stat_id(role: str) -> str:
    """Return the statistic id of a role of the test account."""
    return statistic_id(ACCOUNT, LOCATION, role)


async def rows(hass: HomeAssistant, role: str) -> dict[datetime, tuple[float, float]]:
    """Return {hour: (state, sum)} of every imported hour of a role."""
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        EPOCH,
        None,
        {stat_id(role)},
        "hour",
        None,
        {"state", "sum"},
    )
    return {
        datetime.fromtimestamp(row["start"], tz=UTC): (
            pytest.approx(row["state"]),
            pytest.approx(row["sum"]),
        )
        for row in result.get(stat_id(role), [])
    }


def assert_running_total(series: dict[datetime, tuple[float, float]]) -> None:
    """Check that every hour's total is the previous total plus its own energy."""
    total = 0.0
    for hour in sorted(series):
        state, running = series[hour]
        total += state.expected
        assert running == pytest.approx(total), hour


async def test_first_import_backfills_every_role(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """All history the portal has is imported at the hour it was used."""
    await setup_entry(ha, entry)

    imported = await rows(ha, GRID_IMPORT)
    assert min(imported) == FIRST_HOUR
    assert max(imported) == LAST_HOUR
    # Ten full days and the first seven and a half hours of the eleventh.
    assert len(imported) == 10 * 24 + 8
    assert imported[FIRST_HOUR] == (1.0, 1.0)
    assert imported[SUNNY_HOUR] == (0.2, 10.2)
    # Only two quarter hours of the last hour have been published so far.
    assert imported[LAST_HOUR] == (0.5, 215.5)
    assert_running_total(imported)

    exported = await rows(ha, GRID_EXPORT)
    assert exported[FIRST_HOUR] == (0.0, 0.0)
    assert exported[SUNNY_HOUR] == (1.6, 1.6)
    assert exported[LAST_HOUR] == (0.0, 64.0)

    solar = await rows(ha, SOLAR_PRODUCTION)
    assert solar[SUNNY_HOUR] == (2.4, 2.4)
    assert solar[LAST_HOUR] == (0.0, 96.0)

    cost = await rows(ha, ENERGY_COST)
    assert cost[FIRST_HOUR] == (0.1, 0.1)
    assert cost[SUNNY_HOUR] == (0.0, 1.0)
    assert cost[LAST_HOUR] == (0.05, 20.75)

    credit = await rows(ha, EXPORT_CREDIT)
    assert credit[SUNNY_HOUR] == (0.14, 0.14)
    assert credit[LAST_HOUR] == (0.0, 5.6)


async def test_statistics_are_described_for_the_energy_dashboard(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """Energy roles are kWh totals; money roles use the configured currency."""
    await setup_entry(ha, entry)

    listed = {
        item["statistic_id"]: item
        for item in await get_instance(ha).async_add_executor_job(
            list_statistic_ids, ha, {stat_id(role) for role in ALL_ROLES}
        )
    }

    assert set(listed) == {stat_id(role) for role in ALL_ROLES}
    assert stat_id(GRID_IMPORT) == "nisc_smarthub:12345678_7654321_grid_import"
    energy = listed[stat_id(SOLAR_PRODUCTION)]
    assert energy["name"] == "Example Electric Cooperative solar production"
    assert energy["has_sum"] is True
    assert energy["statistics_unit_of_measurement"] == "kWh"
    assert energy["unit_class"] == "energy"
    money = listed[stat_id(ENERGY_COST)]
    assert money["name"] == "Example Electric Cooperative energy cost"
    assert money["statistics_unit_of_measurement"] == "USD"
    assert money["unit_class"] is None


async def test_later_import_extends_without_double_counting(
    ha: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    patch_client: FakePortal,
    entry: MockConfigEntry,
) -> None:
    """An hour later only a recent window is fetched and totals carry on."""
    await setup_entry(ha, entry)
    before = await rows(ha, GRID_IMPORT)
    patch_client.usage_calls.clear()

    patch_client.data_end += timedelta(hours=1)
    freezer.move_to(NOW + timedelta(hours=1))
    await entry.runtime_data.async_refresh()
    await settle(ha)

    after = await rows(ha, GRID_IMPORT)
    next_hour = LAST_HOUR + timedelta(hours=1)
    assert max(after) == next_hour
    # The hour that was half published is now complete.
    assert after[LAST_HOUR] == (1.0, 216.0)
    assert after[next_hour] == (0.5, 216.5)
    assert_running_total(after)
    assert {hour: after[hour] for hour in before if hour != LAST_HOUR} == {
        hour: before[hour] for hour in before if hour != LAST_HOUR
    }

    interval_calls = [call for call in patch_client.usage_calls if call[1] == "HOURLY"]
    assert {call[2] for call in interval_calls} == {LAST_HOUR - timedelta(days=3)}
    assert len(interval_calls) == 2, "one request per screen"

    assert entry.runtime_data.data_through == datetime(2026, 6, 17, 14, 30, tzinfo=UTC)


async def test_corrected_readings_replace_recent_hours(
    ha: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    patch_client: FakePortal,
    entry: MockConfigEntry,
) -> None:
    """If the utility revises recent readings, the re-imported window follows."""
    await setup_entry(ha, entry)
    before = await rows(ha, GRID_IMPORT)
    window_start = LAST_HOUR - timedelta(days=3)

    patch_client.import_scale = 2.0
    freezer.move_to(NOW + timedelta(minutes=5))
    await entry.runtime_data.async_refresh()
    await settle(ha)

    after = await rows(ha, GRID_IMPORT)
    assert sorted(after) == sorted(before)
    assert_running_total(after)
    for hour in before:
        old_state = before[hour][0].expected
        if hour < window_start:
            assert after[hour] == before[hour], hour
        else:
            assert after[hour][0] == pytest.approx(2 * old_state), hour


async def test_solar_history_is_backfilled_when_a_meter_is_added_later(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """Choosing a production meter later imports its whole history once."""
    entry.add_to_hass(ha)
    ha.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PRODUCTION_METER: None}
    )
    await setup_entry(ha, entry)
    assert await rows(ha, SOLAR_PRODUCTION) == {}
    imported = await rows(ha, GRID_IMPORT)

    assert await ha.config_entries.async_unload(entry.entry_id)
    ha.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PRODUCTION_METER: PRODUCTION_METER}
    )
    patch_client.usage_calls.clear()
    await setup_entry(ha, entry)

    solar = await rows(ha, SOLAR_PRODUCTION)
    assert min(solar) == FIRST_HOUR
    assert solar[LAST_HOUR] == (0.0, 96.0)
    assert await rows(ha, GRID_IMPORT) == imported

    # The next refresh goes back to the short window.
    patch_client.usage_calls.clear()
    await entry.runtime_data.async_refresh()
    await settle(ha)
    starts = {call[2] for call in patch_client.usage_calls if call[1] == "HOURLY"}
    assert starts == {LAST_HOUR - timedelta(days=3)}


async def test_import_failure_leaves_sensors_working(
    ha: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    patch_client: FakePortal,
    entry: MockConfigEntry,
) -> None:
    """A failed import is logged and tried again on the next refresh."""
    patch_client.interval_error = SmartHubError("HTTP 500")

    with caplog.at_level(logging.WARNING, logger="custom_components.nisc_smarthub"):
        await setup_entry(ha, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert "statistics import failed: HTTP 500" in caplog.text
    assert await rows(ha, GRID_IMPORT) == {}
    assert entry.runtime_data.data_through is None

    patch_client.interval_error = None
    await entry.runtime_data.async_refresh()
    await settle(ha)

    assert (await rows(ha, GRID_IMPORT))[LAST_HOUR] == (0.5, 215.5)


async def test_first_import_asks_for_thirteen_months_in_chunks(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """The backfill covers 400 days in consecutive windows of at most 60 days."""
    await setup_entry(ha, entry)

    windows = sorted(
        {
            (start, end)
            for screen, frame, start, end in patch_client.usage_calls
            if frame == "HOURLY" and screen == "USAGE_EXPLORER"
        }
    )
    assert windows[0][0] == NOW - timedelta(days=400)
    assert windows[-1][1] == NOW
    assert all(end - start <= timedelta(days=60) for start, end in windows)
    assert [end for _, end in windows[:-1]] == [start for start, _ in windows[1:]]
    assert DATA_START > windows[0][0]
