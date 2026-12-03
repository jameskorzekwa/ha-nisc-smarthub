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
    LoginPolicy,
    SmartHubConnectionError,
    SmartHubError,
    SmartHubPasswordChangeRequired,
    SmartHubSignInRefused,
    SmartHubTwoFactorRequired,
)
from custom_components.nisc_smarthub.config_flow import (
    HOLD_REASONS,
    NO_PRODUCTION_METER,
    normalize_host,
)
from custom_components.nisc_smarthub.const import (
    CONF_ACCOUNT,
    CONF_PRODUCTION_METER,
    CONF_SERVICE_LOCATION,
    CONF_SIGN_IN_HOLD,
    CONF_UTILITY_NAME,
    DOMAIN,
    HOLD_REFUSED,
    HOLD_UPGRADE,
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
NEW_SIGN_IN = {CONF_USERNAME: "other@example.com", CONF_PASSWORD: "new password"}
POLICY = LoginPolicy(3, "Invalid login. Call Member Services.")
LOCKOUT_NOTICE = (
    "This portal locks a login after 3 refused sign-ins. Its notice reads: "
    "\u201cInvalid login. Call Member Services.\u201d"
)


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
        (SmartHubSignInRefused("no"), "invalid_auth"),
        (SmartHubTwoFactorRequired("code"), "two_factor_required"),
        (SmartHubPasswordChangeRequired("old"), "password_change_required"),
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


async def test_refused_sign_in_shows_the_lockout_rule(
    ha: HomeAssistant, patch_client: FakePortal
) -> None:
    """After a refusal the form says how many more the portal tolerates."""
    patch_client.login_policy = POLICY
    result = await ha.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["description_placeholders"] == {"lockout_notice": ""}

    patch_client.login_error = SmartHubSignInRefused("no")
    result = await ha.config_entries.flow.async_configure(result["flow_id"], SIGN_IN)

    assert result["errors"] == {"base": "invalid_auth"}
    assert result["description_placeholders"] == {"lockout_notice": LOCKOUT_NOTICE}


async def test_two_factor_login_is_refused_without_a_sign_in_attempt(
    ha: HomeAssistant, patch_client: FakePortal
) -> None:
    """A login that needs a code is turned away before the password is sent."""
    patch_client.two_factor_required = True

    result = await start(ha)

    assert result["errors"] == {"base": "two_factor_required"}
    assert patch_client.logins == 0


async def test_sign_in_again_accepts_a_different_email(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """The email can be replaced together with the password."""
    patch_client.login_policy = POLICY
    entry.add_to_hass(ha)
    ha.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_SIGN_IN_HOLD: HOLD_REFUSED}
    )

    result = await entry.start_reauth_flow(ha)

    assert result["step_id"] == "reauth_confirm"
    # Home Assistant adds the entry's name to the placeholders of this dialog.
    assert result["description_placeholders"] == {
        "name": entry.title,
        "account": ACCOUNT,
        "reason": HOLD_REASONS[HOLD_REFUSED],
        "lockout_notice": LOCKOUT_NOTICE,
    }
    # Showing the form must not sign in.
    assert patch_client.logins == 0

    patch_client.login_error = SmartHubSignInRefused("no")
    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_PASSWORD] == PASSWORD
    assert entry.data[CONF_SIGN_IN_HOLD] == HOLD_REFUSED

    patch_client.login_error = None
    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], NEW_SIGN_IN
    )
    await ha.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_USERNAME] == "other@example.com"
    assert entry.data[CONF_PASSWORD] == "new password"
    assert not entry.data[CONF_SIGN_IN_HOLD]
    assert entry.data[CONF_ACCOUNT] == ACCOUNT
    assert patch_client.created[-1] == (HOST, "other@example.com", "new password")


async def test_sign_in_again_explains_an_upgrade(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """After an update the dialog says why it is asking."""
    entry.add_to_hass(ha)
    ha.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_SIGN_IN_HOLD: HOLD_UPGRADE}
    )

    result = await entry.start_reauth_flow(ha)

    assert result["description_placeholders"]["reason"] == HOLD_REASONS[HOLD_UPGRADE]
    assert result["description_placeholders"]["lockout_notice"] == ""


async def test_sign_in_again_rejects_a_login_for_another_account(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """A working login that cannot see this entry's account is not stored."""
    entry.add_to_hass(ha)
    result = await entry.start_reauth_flow(ha)
    patch_client.locations = ("8888888",)

    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], NEW_SIGN_IN
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "wrong_account"}
    assert entry.data[CONF_USERNAME] == USERNAME
    assert entry.data[CONF_PASSWORD] == PASSWORD


async def test_sign_in_again_with_a_two_factor_login(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """A login that needs a code is not tried."""
    entry.add_to_hass(ha)
    result = await entry.start_reauth_flow(ha)
    patch_client.two_factor_required = True

    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], NEW_SIGN_IN
    )

    assert result["errors"] == {"base": "two_factor_required"}
    assert patch_client.logins == 0
    assert entry.data[CONF_USERNAME] == USERNAME


async def test_reconfigure_changes_the_sign_in(
    ha: HomeAssistant, patch_client: FakePortal, entry: MockConfigEntry
) -> None:
    """The sign-in of a working entry can be changed at any time."""
    entry.add_to_hass(ha)

    result = await entry.start_reconfigure_flow(ha)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["description_placeholders"] == {
        "account": ACCOUNT,
        "reason": "",
        "lockout_notice": "",
    }

    patch_client.usage_error = None
    patch_client.locations = ()
    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], NEW_SIGN_IN
    )
    assert result["errors"] == {"base": "wrong_account"}

    patch_client.locations = (LOCATION,)
    result = await ha.config_entries.flow.async_configure(
        result["flow_id"], NEW_SIGN_IN
    )
    await ha.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_USERNAME] == "other@example.com"
    assert entry.data[CONF_PASSWORD] == "new password"
    assert entry.data[CONF_SERVICE_LOCATION] == LOCATION
