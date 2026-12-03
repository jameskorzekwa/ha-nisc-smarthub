"""Shared fixtures."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.nisc_smarthub.const import (
    CONF_ACCOUNT,
    CONF_PRODUCTION_METER,
    CONF_SERVICE_LOCATION,
    CONF_UTILITY_NAME,
    DOMAIN,
)

from .common import (
    ACCOUNT,
    HOST,
    LOCATION,
    PASSWORD,
    PRODUCTION_METER,
    TZ_NAME,
    USERNAME,
    UTILITY_NAME,
    FakePortal,
    local,
)

# The test harness logs every SQL statement of the recorder; keep output readable.
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

# Wednesday noon Mountain time; the portal has data up to 07:30 that morning.
NOW = datetime(2026, 6, 17, 18, 0, tzinfo=UTC)
DATA_START = local(2026, 6, 7)
DATA_END = NOW - timedelta(hours=4, minutes=30)
PERIOD_START = local(2026, 6, 10)


@pytest.fixture(autouse=True)
def no_poll_delay() -> Iterator[None]:
    """Do not wait between usage polls."""
    with patch("custom_components.nisc_smarthub.api.POLL_INTERVAL", 0):
        yield


@pytest.fixture
def portal() -> FakePortal:
    """Return a net-metered portal with a solar production meter."""
    return FakePortal(
        data_start=DATA_START, data_end=DATA_END, period_start=PERIOD_START
    )


@pytest.fixture
def patch_client(portal: FakePortal) -> Iterator[FakePortal]:
    """Make the integration and its config flow talk to the fake portal."""

    def create(session: object, host: str, username: str, password: str) -> FakePortal:
        portal.created.append((host, username, password))
        return portal

    with (
        patch("custom_components.nisc_smarthub.SmartHubClient", side_effect=create),
        patch(
            "custom_components.nisc_smarthub.config_flow.SmartHubClient",
            side_effect=create,
        ),
    ):
        yield portal


@pytest.fixture
def entry() -> MockConfigEntry:
    """Return a config entry for the fake portal's account."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=f"{UTILITY_NAME} (100 Example Way)",
        unique_id=f"{HOST}_{ACCOUNT}_{LOCATION}",
        version=1,
        minor_version=2,
        data={
            CONF_HOST: HOST,
            CONF_USERNAME: USERNAME,
            CONF_PASSWORD: PASSWORD,
            CONF_UTILITY_NAME: UTILITY_NAME,
            CONF_ACCOUNT: ACCOUNT,
            CONF_SERVICE_LOCATION: LOCATION,
            CONF_PRODUCTION_METER: PRODUCTION_METER,
        },
    )


@pytest.fixture
async def ha(
    recorder_mock: Recorder,
    enable_custom_integrations: None,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> HomeAssistant:
    """Return Home Assistant with a recorder, in Mountain time, at NOW.

    The recorder has to be requested before anything that creates the Home
    Assistant instance, so tests use this fixture instead of ``hass``.
    """
    freezer.move_to(NOW)
    await hass.config.async_set_time_zone(TZ_NAME)
    hass.config.currency = "USD"
    return hass


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set up the entry and wait for the statistics import to be recorded."""
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)


async def settle(hass: HomeAssistant) -> None:
    """Wait for background work and for the recorder to write it."""
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
