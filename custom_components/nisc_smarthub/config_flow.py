"""Config flow for NISC SmartHub."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import voluptuous as vol
from aiohttp import ClientSession
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import dt as dt_util

from .api import (
    SmartHubAuthError,
    SmartHubClient,
    SmartHubConnectionError,
    SmartHubError,
    SmartHubPasswordChangeRequired,
    SmartHubTwoFactorRequired,
)
from .const import (
    CONF_ACCOUNT,
    CONF_PRODUCTION_METER,
    CONF_SERVICE_LOCATION,
    CONF_SIGN_IN_HOLD,
    CONF_UTILITY_NAME,
    DOMAIN,
    HOLD_PASSWORD_CHANGE,
    HOLD_REFUSED,
    HOLD_TWO_FACTOR,
    HOLD_UPGRADE,
    SCREEN_USAGE_EXPLORER,
    TIME_FRAME_INTERVAL,
)
from .models import ServiceLocation, parse_locations, parse_usage

_LOGGER = logging.getLogger(__name__)

NO_PRODUCTION_METER = "none"

_HOST_PATTERN = re.compile(
    r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$"
)

_PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)

_CREDENTIALS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
    }
)

# Shown at the top of the sign-in dialog of an entry whose sign-in is on hold.
HOLD_REASONS = {
    HOLD_REFUSED: (
        "The portal refused the stored sign-in. It has not been tried again, "
        "and will not be until you confirm it here."
    ),
    HOLD_TWO_FACTOR: (
        "The portal now asks for a two-factor code for the stored login, which "
        "this integration cannot provide."
    ),
    HOLD_PASSWORD_CHANGE: (
        "The portal wants a new password for the stored login. Set one on the "
        "portal's website first."
    ),
    HOLD_UPGRADE: (
        "Please confirm the sign-in once after this update. The previous "
        "version could not tell whether the portal had refused the stored "
        "password, and trying it again could lock the login."
    ),
}


def normalize_host(value: str) -> str | None:
    """Return the bare host name of a portal address, or None if it is not one."""
    host = value.strip().lower()
    host = re.sub(r"^[a-z]+://", "", host)
    host = re.split(r"[/?#]", host, maxsplit=1)[0]
    return host if _HOST_PATTERN.match(host) else None


class SmartHubConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a SmartHub service location."""

    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self) -> None:
        """Initialize the flow."""
        self._session: ClientSession | None = None
        self._client: SmartHubClient | None = None
        self._data: dict[str, Any] = {}
        self._locations: list[ServiceLocation] = []
        self._location: ServiceLocation | None = None
        self._candidates: list[str] = []

    def _new_client(self, host: str, username: str, password: str) -> SmartHubClient:
        """Return a client that shares this flow's HTTP session.

        The session belongs to the flow and nothing else. Left to itself, Home
        Assistant ties a session created while a config entry is being set up
        to that entry and closes it the moment the setup fails, which is
        exactly when the sign-in dialog is opened.
        """
        if self._session is None:
            self._session = async_create_clientsession(self.hass, auto_cleanup=False)
        return SmartHubClient(self._session, host, username, password)

    @callback
    def async_remove(self) -> None:
        """Release the HTTP session when the flow ends."""
        if self._session is not None:
            self._session.detach()

    async def _async_sign_in(self, client: SmartHubClient) -> str | None:
        """Sign in and return None, or the key of the error to show."""
        # Ask first whether a code is needed: finding that out by signing in
        # would count as a refused sign-in.
        if await client.async_requires_two_factor():
            return "two_factor_required"
        try:
            await client.async_login()
        except SmartHubTwoFactorRequired:
            return "two_factor_required"
        except SmartHubPasswordChangeRequired:
            return "password_change_required"
        except SmartHubAuthError:
            return "invalid_auth"
        except SmartHubConnectionError:
            return "cannot_connect"
        except SmartHubError:
            _LOGGER.exception("Unexpected sign-in response from %s", client.host)
            return "unknown"
        return None

    @staticmethod
    async def _async_lockout_notice(client: SmartHubClient) -> str:
        """Describe the portal's rule for refused sign-ins, if it publishes one.

        The rule only adds a warning to a dialog. Whatever goes wrong while
        fetching it, the dialog must still open.
        """
        try:
            policy = await client.async_get_login_policy()
        except Exception:
            _LOGGER.debug("Could not read the portal's lockout rule", exc_info=True)
            return ""
        if policy is None:
            return ""
        parts = []
        if policy.lockout_limit:
            parts.append(
                f"This portal locks a login after {policy.lockout_limit} "
                "refused sign-ins."
            )
        if policy.locked_message:
            parts.append(f"Its notice reads: \u201c{policy.locked_message}\u201d")
        return " ".join(parts)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the portal address and the sign-in."""
        errors: dict[str, str] = {}
        lockout_notice = ""
        if user_input is not None:
            host = normalize_host(user_input[CONF_HOST])
            if host is None:
                errors[CONF_HOST] = "invalid_host"
            else:
                client = self._new_client(
                    host, user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
                )
                error = await self._async_sign_in(client)
                locations: list[ServiceLocation] = []
                if error is None:
                    try:
                        locations = parse_locations(await client.async_get_user_data())
                    except SmartHubError:
                        error = "cannot_connect"
                    else:
                        if not locations:
                            error = "no_accounts"
                if error is None:
                    self._client = client
                    self._locations = locations
                    self._data = {
                        CONF_HOST: host,
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_UTILITY_NAME: await client.async_get_utility_name()
                        or host,
                    }
                    if len(locations) == 1:
                        return await self._async_select_location(locations[0])
                    return await self.async_step_account()
                errors["base"] = error
                if error == "invalid_auth":
                    lockout_notice = await self._async_lockout_notice(client)

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_HOST): str,
                        vol.Required(CONF_USERNAME): str,
                        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
                    }
                ),
                user_input,
            ),
            description_placeholders={"lockout_notice": lockout_notice},
            errors=errors,
        )

    async def async_step_account(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose one of several service locations."""
        choices = {
            f"{location.account}/{location.service_location}": (
                f"{location.account} – {location.address}"
                if location.address
                else location.account
            )
            for location in self._locations
        }
        if user_input is not None:
            chosen = next(
                location
                for location in self._locations
                if f"{location.account}/{location.service_location}"
                == user_input[CONF_ACCOUNT]
            )
            return await self._async_select_location(chosen)
        return self.async_show_form(
            step_id="account",
            data_schema=vol.Schema({vol.Required(CONF_ACCOUNT): vol.In(choices)}),
        )

    async def _async_select_location(
        self, location: ServiceLocation
    ) -> ConfigFlowResult:
        """Record the location and look for a solar production meter."""
        assert self._client is not None
        await self.async_set_unique_id(
            f"{self._data[CONF_HOST]}_{location.account}_{location.service_location}"
        )
        self._abort_if_unique_id_configured()
        self._location = location

        now = dt_util.utcnow()
        try:
            usage = parse_usage(
                await self._client.async_poll_usage(
                    account=location.account,
                    service_location=location.service_location,
                    screen=SCREEN_USAGE_EXPLORER,
                    time_frame=TIME_FRAME_INTERVAL,
                    start=now - timedelta(days=3),
                    end=now,
                ),
                dt_util.get_default_time_zone(),
            )
        except SmartHubError:
            _LOGGER.exception(
                "Could not read the meters of account %s", location.account
            )
            return self.async_abort(reason="cannot_connect")

        self._candidates = usage.production_candidates()
        if self._candidates:
            return await self.async_step_meters()
        return self._async_create(None)

    async def async_step_meters(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which meter, if any, measures solar production."""
        if user_input is not None:
            chosen = user_input[CONF_PRODUCTION_METER]
            return self._async_create(None if chosen == NO_PRODUCTION_METER else chosen)
        choices = {meter: meter for meter in self._candidates}
        choices[NO_PRODUCTION_METER] = "No solar production meter"
        return self.async_show_form(
            step_id="meters",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_PRODUCTION_METER, default=self._candidates[0]
                    ): vol.In(choices)
                }
            ),
        )

    def _async_create(self, production_meter: str | None) -> ConfigFlowResult:
        assert self._location is not None
        utility = self._data[CONF_UTILITY_NAME]
        title = (
            f"{utility} ({self._location.address})"
            if self._location.address
            else f"{utility} ({self._location.account})"
        )
        return self.async_create_entry(
            title=title,
            data={
                **self._data,
                CONF_ACCOUNT: self._location.account,
                CONF_SERVICE_LOCATION: self._location.service_location,
                CONF_PRODUCTION_METER: production_meter,
            },
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start again after the stored sign-in stopped being usable."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the sign-in again."""
        return await self._async_step_credentials(
            "reauth_confirm", self._get_reauth_entry(), user_input
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the email and password of an entry."""
        return await self._async_step_credentials(
            "reconfigure", self._get_reconfigure_entry(), user_input
        )

    async def _async_step_credentials(
        self, step_id: str, entry: ConfigEntry, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Ask for an email and password for ``entry`` and check them.

        The email may differ from the stored one, as long as the login can see
        the account and service location the entry was set up for.
        """
        errors: dict[str, str] = {}
        host = entry.data[CONF_HOST]
        username = entry.data[CONF_USERNAME]
        if user_input is None:
            client = self._new_client(host, username, "")
        else:
            username = user_input[CONF_USERNAME]
            client = self._new_client(host, username, user_input[CONF_PASSWORD])
            error = await self._async_sign_in(client)
            if error is None:
                try:
                    locations = parse_locations(await client.async_get_user_data())
                except SmartHubError:
                    error = "cannot_connect"
                else:
                    wanted = (
                        entry.data[CONF_ACCOUNT],
                        entry.data[CONF_SERVICE_LOCATION],
                    )
                    if wanted not in {
                        (location.account, location.service_location)
                        for location in locations
                    }:
                        error = "wrong_account"
            if error is None:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_USERNAME: username,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_SIGN_IN_HOLD: None,
                    },
                )
            errors["base"] = error

        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(
                _CREDENTIALS_SCHEMA, {CONF_USERNAME: username}
            ),
            description_placeholders={
                "account": entry.data[CONF_ACCOUNT],
                "reason": HOLD_REASONS.get(entry.data.get(CONF_SIGN_IN_HOLD), ""),
                "lockout_notice": await self._async_lockout_notice(client),
            },
            errors=errors,
        )
