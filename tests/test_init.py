"""Tests for setup and the sensors."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.nisc_smarthub.api import (
    SmartHubAuthError,
    SmartHubConnectionError,
    SmartHubError,
)
from custom_components.nisc_smarthub.const import CONF_PRODUCTION_METER, DOMAIN

from .common import ACCOUNT, PASSWORD, USERNAME, UTILITY_NAME, FakePortal
from .conftest import setup_entry

ALL_SENSORS = {
    "billing_period_grid_import",
    "billing_period_grid_export",
    "billing_period_solar_production",
    "billing_period_home_consumption",
    "billing_period_energy_cost",
    "latest_day_grid_import",
    "latest_day_grid_export",
    "latest_day_solar_production",
    "latest_day_home_consumption",
    "last_bill",
    "balance_due",
    "data_through",
}


def sensor_keys(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    """Return the keys of the sensors the entry created."""
    prefix = f"{entry.unique_id}_"
    return {
        entity.unique_id.removeprefix(prefix)
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    }


def sensor(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> State:
    """Return the state of one sensor of the entry."""
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.unique_id}_{key}"
    )
    assert entity_id is not None, key
    state = hass.states.get(entity_id)
    assert state is not None, key
    return state


def values(hass: HomeAssistant, entry: MockConfigEntry, prefix: str) -> dict[str, Any]:
    """Return the numeric sensors whose key starts with ``prefix``."""
    return {
        key.removeprefix(prefix): float(sensor(hass, entry, key).state)
        for key in sorted(sensor_keys(hass, entry))
        if key.startswith(prefix)
    }


async def test_solar_home_sensors(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """A net-metered solar home gets import, export, production and home use.

    The billing period began on 10 June and the portal has data up to 07:30 on
    17 June: seven full days plus 30 quarter hours at 0.25 kWh.
    """
    await setup_entry(ha, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert sensor_keys(ha, entry) == ALL_SENSORS
    assert values(ha, entry, "billing_period_") == {
        "energy_cost": 10.83,
        "grid_export": 44.8,
        "grid_import": 153.1,
        "home_consumption": 175.5,
        "solar_production": 67.2,
    }
    assert values(ha, entry, "latest_day_") == {
        "grid_export": 6.4,
        "grid_import": 20.8,
        "home_consumption": 24.0,
        "solar_production": 9.6,
    }

    period = sensor(ha, entry, "billing_period_grid_import")
    assert period.attributes["period_start"] == date(2026, 6, 10)
    assert period.attributes["unit_of_measurement"] == "kWh"
    assert period.attributes["device_class"] == "energy"
    assert "state_class" not in period.attributes
    assert sensor(ha, entry, "latest_day_grid_import").attributes["date"] == date(
        2026, 6, 16
    )

    bill = sensor(ha, entry, "last_bill")
    assert float(bill.state) == 123.45
    assert bill.attributes["billing_period"] == "Jun 2026"
    assert bill.attributes["unit_of_measurement"] == "USD"
    balance = sensor(ha, entry, "balance_due")
    assert float(balance.state) == 42.0
    assert balance.attributes["due"].isoformat() == "2026-06-25T06:00:00+00:00"

    assert sensor(ha, entry, "data_through").state == "2026-06-17T13:30:00+00:00"
    assert (
        sensor(ha, entry, "billing_period_grid_import").entity_id
        == "sensor.example_electric_cooperative_billing_period_grid_import"
    )

    (device,) = dr.async_entries_for_config_entry(dr.async_get(ha), entry.entry_id)
    assert device.identifiers == {(DOMAIN, entry.unique_id)}
    assert device.name == UTILITY_NAME
    assert device.entry_type is dr.DeviceEntryType.SERVICE


async def test_account_without_net_metering_has_no_solar_sensors(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """An ordinary account only gets what its single meter can tell."""
    patch_client.net_metered = False
    entry.add_to_hass(ha)
    ha.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PRODUCTION_METER: None}
    )

    await setup_entry(ha, entry)

    assert sensor_keys(ha, entry) == {
        "billing_period_grid_import",
        "billing_period_energy_cost",
        "latest_day_grid_import",
        "last_bill",
        "balance_due",
        "data_through",
    }
    # Seven full days at 24 kWh plus 30 quarter hours at 0.25 kWh.
    assert values(ha, entry, "billing_period_") == {
        "energy_cost": 17.55,
        "grid_import": 175.5,
    }
    assert not any("NET_METER_ANALYSIS" in call for call in patch_client.usage_calls), (
        "an account without a net meter must not be asked for net meter data"
    )


async def test_solar_home_without_a_chosen_production_meter(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """Without a production meter there is import and export, but no home use."""
    entry.add_to_hass(ha)
    ha.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PRODUCTION_METER: None}
    )

    await setup_entry(ha, entry)

    assert sensor_keys(ha, entry) == ALL_SENSORS - {
        "billing_period_solar_production",
        "billing_period_home_consumption",
        "latest_day_solar_production",
        "latest_day_home_consumption",
    }


async def test_billing_period_falls_back_to_the_calendar_month(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """When the portal reports no meter read, the month to date is shown."""
    patch_client.period_start = None

    await setup_entry(ha, entry)

    period = sensor(ha, entry, "billing_period_grid_import")
    assert period.attributes["period_start"] == date(2026, 6, 1)
    # Data starts on 7 June: ten full days plus the morning of the 17th.
    assert float(period.state) == 215.5


async def test_billing_outage_does_not_take_energy_sensors_down(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """If only the billing pages fail, the energy figures still update."""
    patch_client.billing_error = SmartHubError("HTTP 500")

    await setup_entry(ha, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert float(sensor(ha, entry, "billing_period_grid_import").state) == 153.1
    assert sensor(ha, entry, "last_bill").state == STATE_UNKNOWN
    assert sensor(ha, entry, "balance_due").state == STATE_UNKNOWN


async def test_rejected_password_asks_to_sign_in_again(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """A rejected sign-in stops setup and opens the reauthentication flow."""
    patch_client.usage_error = SmartHubAuthError("rejected")

    await setup_entry(ha, entry)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = ha.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


@pytest.mark.parametrize(
    "error", [SmartHubConnectionError("down"), SmartHubError("HTTP 500")]
)
async def test_portal_outage_is_retried(
    ha: HomeAssistant,
    patch_client: FakePortal,
    entry: MockConfigEntry,
    error: Exception,
) -> None:
    """An unreachable or failing portal leaves the entry waiting to retry."""
    patch_client.usage_error = error

    await setup_entry(ha, entry)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert ha.config_entries.flow.async_progress_by_handler(DOMAIN) == []


async def test_unload(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """The entry unloads cleanly."""
    await setup_entry(ha, entry)

    assert await ha.config_entries.async_unload(entry.entry_id)
    await ha.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_diagnostics_hide_the_account(
    ha: HomeAssistant,
    hass_client: ClientSessionGenerator,
    patch_client: FakePortal,
    entry: MockConfigEntry,
) -> None:
    """Diagnostics carry the figures but not who they belong to."""
    await setup_entry(ha, entry)

    diagnostics = await get_diagnostics_for_config_entry(ha, hass_client, entry)

    text = str(diagnostics)
    for secret in (USERNAME, PASSWORD, ACCOUNT, "Example Way"):
        assert secret not in text
    assert diagnostics["data"]["period_totals"]["grid_import"] == 153.1
    assert diagnostics["last_update_success"] is True
