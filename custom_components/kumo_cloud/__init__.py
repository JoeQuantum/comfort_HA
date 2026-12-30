"""The Kumo Cloud integration."""

from __future__ import annotations

import logging

import aiohttp
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from .api import KumoCloudAPI, KumoCloudAuthError, KumoCloudConnectionError
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_RESEND_UNDONE,
    CONF_SENSORS_ONLY,
    CONF_SITE_ID,
)
from .coordinator import KumoCloudConfigEntry, KumoCloudDataUpdateCoordinator
from .push import KumoCloudPush

_LOGGER = logging.getLogger(__name__)

def _platforms(coordinator: KumoCloudDataUpdateCoordinator) -> list[Platform]:
    # Options already contain the new value when HA unloads the old instance.
    if coordinator.sensors_only:
        return [Platform.SENSOR]
    return [Platform.CLIMATE, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: KumoCloudConfigEntry) -> bool:
    """Set up Kumo Cloud from a config entry."""

    expected_refresh = entry.data.get(CONF_REFRESH_TOKEN)

    def persist_tokens() -> None:
        """Persist a rotation unless a newer login already replaced this session."""
        nonlocal expected_refresh
        if entry.data.get(CONF_REFRESH_TOKEN) != expected_refresh:
            return
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_ACCESS_TOKEN: api.access_token,
                CONF_REFRESH_TOKEN: api.refresh_token,
            },
        )
        expected_refresh = api.refresh_token

    api = KumoCloudAPI(hass, on_token_update=persist_tokens)
    api.username = entry.data[CONF_USERNAME]
    api.access_token = entry.data.get(CONF_ACCESS_TOKEN)
    api.refresh_token = expected_refresh

    try:
        if not api.access_token or not api.refresh_token:
            raise KumoCloudAuthError("Sign in to replace missing credentials")
        await api.get_account_info()
        # A rotated pair is persisted immediately, even if setup is interrupted.
        # Only remove a legacy password once the saved pair has worked.
        if (
            CONF_PASSWORD in entry.data
            and entry.data.get(CONF_ACCESS_TOKEN) == api.access_token
            and entry.data.get(CONF_REFRESH_TOKEN) == api.refresh_token
        ):
            data = dict(entry.data)
            del data[CONF_PASSWORD]
            hass.config_entries.async_update_entry(entry, data=data)

    except KumoCloudAuthError as err:
        raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
    except (KumoCloudConnectionError, aiohttp.ClientError, OSError) as err:
        raise ConfigEntryNotReady(f"Unable to connect: {err}") from err

    coordinator = KumoCloudDataUpdateCoordinator(
        hass, api, entry.data[CONF_SITE_ID], config_entry=entry
    )
    coordinator.sensors_only = entry.options.get(CONF_SENSORS_ONLY, False)
    coordinator.resend_undone = entry.options.get(CONF_RESEND_UNDONE, False)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_options_changed))

    await hass.config_entries.async_forward_entry_setups(entry, _platforms(coordinator))

    # Push complements the poll; setup never waits for or depends on it.
    push = KumoCloudPush(hass, api, coordinator)
    coordinator.push = push
    entry.async_on_unload(push.async_stop)
    push.start()

    return True


async def async_unload_entry(hass: HomeAssistant, entry: KumoCloudConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, _platforms(entry.runtime_data))


async def _options_changed(hass: HomeAssistant, entry: KumoCloudConfigEntry) -> None:
    """Token rotations also trigger listeners. Reload only for a mode change.

    The resend option applies at once: a reload would fail calls that wait for their
    setpoints to go out.
    """
    entry.runtime_data.resend_undone = entry.options.get(CONF_RESEND_UNDONE, False)
    if entry.options.get(CONF_SENSORS_ONLY, False) != entry.runtime_data.sensors_only:
        await hass.config_entries.async_reload(entry.entry_id)
