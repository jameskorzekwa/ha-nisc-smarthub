"""Config flow for NISC SmartHub."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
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
)
from .const import (
    CONF_ACCOUNT,
    CONF_PRODUCTION_METER,
    CONF_SERVICE_LOCATION,
    CONF_UTILITY_NAME,
    DOMAIN,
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


def normalize_host(value: str) -> str | None:
    """Return the bare host name of a portal address, or None if it is not one."""
    host = value.strip().lower()
    host = re.sub(r"^[a-z]+://", "", host)
    host = re.split(r"[/?#]", host, maxsplit=1)[0]
    return host if _HOST_PATTERN.match(host) else None


class SmartHubConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a SmartHub service location."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._client: SmartHubClient | None = None
        self._data: dict[str, Any] = {}
        self._locations: list[ServiceLocation] = []
        self._location: ServiceLocation | None = None
        self._candidates: list[str] = []

    async def _async_sign_in(
        self, host: str, username: str, password: str
    ) -> tuple[SmartHubClient | None, str | None]:
        """Sign in and return the client, or the error key to show."""
        client = SmartHubClient(
            async_create_clientsession(self.hass), host, username, password
        )
        try:
            await client.async_login()
        except SmartHubAuthError:
            return None, "invalid_auth"
        except SmartHubConnectionError:
            return None, "cannot_connect"
        except SmartHubError:
            _LOGGER.exception("Unexpected sign-in response from %s", host)
            return None, "unknown"
        return client, None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the portal address and the sign-in."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = normalize_host(user_input[CONF_HOST])
            if host is None:
                errors[CONF_HOST] = "invalid_host"
            else:
                client, error = await self._async_sign_in(
                    host, user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
                )
                if client is None:
                    errors["base"] = error or "unknown"
                else:
                    try:
                        locations = parse_locations(await client.async_get_user_data())
                    except SmartHubError:
                        errors["base"] = "cannot_connect"
                    else:
                        if not locations:
                            errors["base"] = "no_accounts"
                        else:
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
        """Start again after the portal rejected the stored sign-in."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the current password."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            client, error = await self._async_sign_in(
                entry.data[CONF_HOST],
                entry.data[CONF_USERNAME],
                user_input[CONF_PASSWORD],
            )
            if client is not None:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
            errors["base"] = error or "unknown"
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR}),
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )
