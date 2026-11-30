"""Tests for the config flow."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.nisc_smarthub.api import (
    SmartHubAuthError,
    SmartHubConnectionError,
    SmartHubError,
)
from custom_components.nisc_smarthub.config_flow import (
    NO_PRODUCTION_METER,
    normalize_host,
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
    USERNAME,
    UTILITY_NAME,
    FakePortal,
)

SIGN_IN = {CONF_HOST: HOST, CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD}


@pytest.fixture(autouse=True)
def skip_setup() -> Iterator[None]:
    """Do not set the entry up after the flow creates it."""
    with patch("custom_components.nisc_smarthub.async_setup_entry", return_value=True):
        yield


@pytest.mark.parametrize(
    ("typed", "host"),
    [
        ("example.smarthub.coop", "example.smarthub.coop"),
        ("  HTTPS://Example.SmartHub.coop/ui/#/login ", "example.smarthub.coop"),
        ("example.smarthub.coop?x=1", "example.smarthub.coop"),
        ("example", None),
        ("exa mple.coop", None),
        ("", None),
    ],
)
def test_normalize_host(typed: str, host: str | None) -> None:
    """A pasted portal address is reduced to its host name."""
    assert normalize_host(typed) == host


async def start(hass: HomeAssistant, user_input: dict[str, str] | None = None):
    """Open the flow and submit the sign-in form."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input or SIGN_IN
    )


async def test_solar_home_chooses_its_production_meter(
    ha: HomeAssistant, patch_client: FakePortal
) -> None:
    """A net-metered location with a second meter is asked which one is solar."""
    result = await start(
        ha, {**SIGN_IN, CONF_HOST: "https://Example.SmartHub.coop/ui/#/login"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "meters"

    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PRODUCTION_METER: PRODUCTION_METER}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"{UTILITY_NAME} (100 Example Way)"
    assert result["data"] == {
        CONF_HOST: HOST,
        CONF_USERNAME: USERNAME,
        CONF_PASSWORD: PASSWORD,
        CONF_UTILITY_NAME: UTILITY_NAME,
        CONF_ACCOUNT: ACCOUNT,
        CONF_SERVICE_LOCATION: LOCATION,
        CONF_PRODUCTION_METER: PRODUCTION_METER,
    }
    assert result["result"].unique_id == f"{HOST}_{ACCOUNT}_{LOCATION}"


async def test_second_meter_can_be_left_out(
    ha: HomeAssistant, patch_client: FakePortal
) -> None:
    """The other meter does not have to be a production meter."""
    result = await start(ha)
    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PRODUCTION_METER: NO_PRODUCTION_METER}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PRODUCTION_METER] is None


async def test_account_without_net_metering_skips_the_meter_step(
    ha: HomeAssistant, patch_client: FakePortal
) -> None:
    """An ordinary account is created straight after sign-in."""
    patch_client.net_metered = False
    patch_client.utility_name = None

    result = await start(ha)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"{HOST} (100 Example Way)"
    assert result["data"][CONF_PRODUCTION_METER] is None
    assert result["data"][CONF_UTILITY_NAME] == HOST


async def test_several_locations_are_offered(
    ha: HomeAssistant, patch_client: FakePortal
) -> None:
    """With more than one service location the user picks one."""
    patch_client.locations = (LOCATION, "8888888")

    result = await start(ha)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "account"

    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT: f"{ACCOUNT}/8888888"}
    )
    assert result["step_id"] == "meters"
    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PRODUCTION_METER: PRODUCTION_METER}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SERVICE_LOCATION] == "8888888"


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (SmartHubAuthError("no"), "invalid_auth"),
        (SmartHubConnectionError("down"), "cannot_connect"),
        (SmartHubError("odd"), "unknown"),
    ],
)
async def test_sign_in_errors_can_be_retried(
    ha: HomeAssistant, patch_client: FakePortal, error: Exception, shown: str
) -> None:
    """A failed sign-in shows why and the form can be submitted again."""
    patch_client.login_error = error

    result = await start(ha)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": shown}

    patch_client.login_error = None
    result = await ha.config_entries.flow.async_configure(result["flow_id"], SIGN_IN)
    assert result["step_id"] == "meters"


async def test_bad_portal_address(ha: HomeAssistant, patch_client: FakePortal) -> None:
    """Something that is not a host name is refused before any request."""
    result = await start(ha, {**SIGN_IN, CONF_HOST: "my utility"})

    assert result["errors"] == {CONF_HOST: "invalid_host"}
    assert patch_client.logins == 0


async def test_sign_in_without_an_electric_account(
    ha: HomeAssistant, patch_client: FakePortal
) -> None:
    """A sign-in with nothing to monitor says so."""
    patch_client.locations = ()

    result = await start(ha)

    assert result["errors"] == {"base": "no_accounts"}


async def test_meters_cannot_be_read(
    ha: HomeAssistant, patch_client: FakePortal
) -> None:
    """If the portal fails while listing meters the flow ends with the reason."""
    patch_client.usage_error = SmartHubError("HTTP 500")

    result = await start(ha)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


async def test_same_location_is_not_added_twice(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """A service location that is already set up is refused."""
    entry.add_to_hass(ha)

    result = await start(ha)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_stores_the_new_password(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """After a password change the new one is checked and saved."""
    entry.add_to_hass(ha)
    result = await entry.start_reauth_flow(ha)
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"]["username"] == USERNAME

    patch_client.login_error = SmartHubAuthError("no")
    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_PASSWORD] == PASSWORD

    patch_client.login_error = None
    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new password"}
    )
    await ha.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new password"
    assert entry.data[CONF_ACCOUNT] == ACCOUNT
