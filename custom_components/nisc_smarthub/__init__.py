"""NISC SmartHub: utility meter data for the Energy dashboard."""

from __future__ import annotations

from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import SmartHubClient
from .const import CONF_SIGN_IN_HOLD, HOLD_UPGRADE
from .coordinator import SmartHubConfigEntry, SmartHubCoordinator

PLATFORMS = [Platform.SENSOR]


async def async_migrate_entry(hass: HomeAssistant, entry: SmartHubConfigEntry) -> bool:
    """Bring an entry made by an older version up to date."""
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        # Version 1.1 did not record that a portal had refused the stored
        # sign-in, and tried it again at every start. Whether this entry's
        # sign-in still works is unknown, and finding out by trying could be
        # the refused sign-in that locks the login. So ask the user once.
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_SIGN_IN_HOLD: HOLD_UPGRADE},
            minor_version=2,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SmartHubConfigEntry) -> bool:
    """Set up one SmartHub service location."""
    if hold := entry.data.get(CONF_SIGN_IN_HOLD):
        # Do not contact the portal: see const.HOLD_REFUSED.
        raise ConfigEntryAuthFailed(
            f"The stored sign-in is on hold ({hold}) until it is confirmed"
        )
    client = SmartHubClient(
        async_create_clientsession(hass),
        entry.data[CONF_HOST],
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
    )
    coordinator = SmartHubCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SmartHubConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
