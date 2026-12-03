"""Tests for setup and the sensors."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, STATE_UNKNOWN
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
    SmartHubPasswordChangeRequired,
    SmartHubSignInRefused,
    SmartHubTwoFactorRequired,
)
from custom_components.nisc_smarthub.const import (
    CONF_PRODUCTION_METER,
    CONF_SIGN_IN_HOLD,
    DOMAIN,
    HOLD_PASSWORD_CHANGE,
    HOLD_REFUSED,
    HOLD_TWO_FACTOR,
    HOLD_UPGRADE,
)

from .common import ACCOUNT, PASSWORD, USERNAME, UTILITY_NAME, FakePortal, local
from .conftest import settle, setup_entry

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


def reauth_flows(hass: HomeAssistant) -> list[str]:
    """Return the sources of the flows in progress for the integration."""
    return [
        flow["context"]["source"]
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    ]


@pytest.mark.parametrize(
    ("error", "hold"),
    [
        (SmartHubSignInRefused("refused"), HOLD_REFUSED),
        (SmartHubTwoFactorRequired("code"), HOLD_TWO_FACTOR),
        (SmartHubPasswordChangeRequired("old"), HOLD_PASSWORD_CHANGE),
        (SmartHubAuthError("other"), HOLD_REFUSED),
    ],
)
async def test_refused_sign_in_is_put_on_hold(
    ha: HomeAssistant,
    patch_client: FakePortal,
    entry: MockConfigEntry,
    error: Exception,
    hold: str,
) -> None:
    """A refused sign-in stops setup, is recorded, and asks the user."""
    patch_client.usage_error = error

    await setup_entry(ha, entry)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.data[CONF_SIGN_IN_HOLD] == hold
    assert reauth_flows(ha) == [SOURCE_REAUTH]


async def test_refused_sign_in_is_not_retried_after_a_restart(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """A restart must not send a refused password again.

    Portals lock a login after a few refused sign-ins. Trying the stored
    password at every start would lock it without anyone noticing.
    """
    patch_client.usage_error = SmartHubSignInRefused("refused")
    await setup_entry(ha, entry)
    clients = len(patch_client.sign_in_clients)
    requests = len(patch_client.usage_calls)
    patch_client.usage_error = None  # the portal would accept it now

    for _ in range(3):
        await ha.config_entries.async_reload(entry.entry_id)
        await settle(ha)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(patch_client.sign_in_clients) == clients == 1
    assert len(patch_client.usage_calls) == requests
    assert patch_client.logins == 0
    assert reauth_flows(ha) == [SOURCE_REAUTH]


async def test_signing_in_again_ends_the_hold(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """Once the user confirms a sign-in, the entry loads and stays loaded."""
    patch_client.usage_error = SmartHubSignInRefused("refused")
    await setup_entry(ha, entry)
    patch_client.usage_error = None
    (flow,) = ha.config_entries.flow.async_progress_by_handler(DOMAIN)

    result = await ha.config_entries.flow.async_configure(
        flow["flow_id"],
        {CONF_USERNAME: "other@example.com", CONF_PASSWORD: "new password"},
    )
    await settle(ha)

    assert result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert not entry.data[CONF_SIGN_IN_HOLD]
    assert float(sensor(ha, entry, "billing_period_grid_import").state) == 153.1

    await ha.config_entries.async_reload(entry.entry_id)
    await settle(ha)
    assert entry.state is ConfigEntryState.LOADED


async def test_refusal_during_the_statistics_import(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """A refusal in the background import also stops every further request."""
    patch_client.interval_error = SmartHubSignInRefused("refused")

    await setup_entry(ha, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_SIGN_IN_HOLD] == HOLD_REFUSED
    assert reauth_flows(ha) == [SOURCE_REAUTH]

    requests = len(patch_client.usage_calls)
    patch_client.interval_error = None
    await entry.runtime_data.async_refresh()
    await settle(ha)

    assert len(patch_client.usage_calls) == requests
    assert entry.runtime_data.last_update_success is False


async def test_entry_from_the_first_version_asks_before_signing_in(
    ha: HomeAssistant, patch_client: FakePortal
) -> None:
    """An upgraded entry does not gamble a sign-in attempt on an unknown password.

    The first version did not record refusals, so the stored password may be
    one the portal has already refused.
    """
    old = MockConfigEntry(
        domain=DOMAIN,
        title="Example",
        unique_id="old",
        version=1,
        minor_version=1,
        data={
            "host": "example.smarthub.coop",
            "username": USERNAME,
            "password": PASSWORD,
            "utility_name": UTILITY_NAME,
            "account": ACCOUNT,
            "service_location": "7654321",
            "production_meter": None,
        },
    )

    await setup_entry(ha, old)

    assert old.minor_version == 2
    assert old.data[CONF_SIGN_IN_HOLD] == HOLD_UPGRADE
    assert old.data[CONF_PASSWORD] == PASSWORD
    assert old.state is ConfigEntryState.SETUP_ERROR
    assert patch_client.sign_in_clients == []
    assert patch_client.usage_calls == []
    assert reauth_flows(ha) == [SOURCE_REAUTH]


async def test_entry_from_a_newer_version_is_left_alone(
    ha: HomeAssistant, patch_client: FakePortal
) -> None:
    """An entry written by a later major version is not touched."""
    newer = MockConfigEntry(domain=DOMAIN, version=2, data={"host": "x"})

    await setup_entry(ha, newer)

    assert newer.state is ConfigEntryState.MIGRATION_ERROR
    assert CONF_SIGN_IN_HOLD not in newer.data
    assert patch_client.created == []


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


async def test_latest_day_waits_until_the_day_is_complete(
    ha: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    patch_client: FakePortal,
    entry: MockConfigEntry,
) -> None:
    """Just after midnight yesterday's readings are not all in yet.

    At 00:30 the portal has readings up to 20:00 the evening before. Yesterday
    then totals 16.8 kWh instead of its final 20.8, so the day before is the
    latest complete one until the rest arrives.
    """
    freezer.move_to(local(2026, 6, 17, 0, 30))
    patch_client.data_end = local(2026, 6, 16, 20, 0)
    await setup_entry(ha, entry)
    # The import has now established how far the readings go.
    await entry.runtime_data.async_refresh()
    await settle(ha)

    latest = sensor(ha, entry, "latest_day_grid_import")
    assert latest.attributes["date"] == date(2026, 6, 15)
    assert float(latest.state) == 20.8

    # Three hours later the readings have passed midnight.
    freezer.move_to(local(2026, 6, 17, 3, 30))
    patch_client.data_end = local(2026, 6, 17, 0, 30)
    await entry.runtime_data.async_refresh()
    await settle(ha)
    await entry.runtime_data.async_refresh()
    await settle(ha)

    latest = sensor(ha, entry, "latest_day_grid_import")
    assert latest.attributes["date"] == date(2026, 6, 16)
    assert float(latest.state) == 20.8

    # After a restart the same answer comes from the imported statistics.
    await ha.config_entries.async_reload(entry.entry_id)
    await settle(ha)

    latest = sensor(ha, entry, "latest_day_grid_import")
    assert latest.attributes["date"] == date(2026, 6, 16)
    assert float(latest.state) == 20.8


async def test_sign_in_dialog_opened_by_a_failed_setup_keeps_its_session(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """The dialog a failed setup opens must be able to reach the portal.

    Home Assistant closes every HTTP session created while an entry is being
    set up as soon as that setup fails. The dialog is created in exactly that
    moment, so it needs a session of its own, which it closes when it ends.
    """
    patch_client.usage_error = SmartHubSignInRefused("refused")
    await setup_entry(ha, entry)
    (progress,) = ha.config_entries.flow.async_progress_by_handler(DOMAIN)
    flow = ha.config_entries.flow._progress[progress["flow_id"]]

    session = flow._session
    assert session is not None
    assert not session.closed

    ha.config_entries.flow.async_abort(progress["flow_id"])
    assert session.closed


async def test_sign_in_dialog_opens_even_if_the_lockout_lookup_breaks(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """The lockout rule only decorates the dialog; it must never prevent it."""
    patch_client.usage_error = SmartHubSignInRefused("refused")
    patch_client.policy_error = RuntimeError("unexpected")

    await setup_entry(ha, entry)

    (progress,) = ha.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert progress["step_id"] == "reauth_confirm"
    assert progress["context"]["source"] == SOURCE_REAUTH
