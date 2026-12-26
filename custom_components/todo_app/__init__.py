"""The Todo App integration."""

from __future__ import annotations

from homeassistant.const import CONF_API_TOKEN, CONF_URL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .api import TodoAppAuthError, TodoAppClient, TodoAppError
from .const import DOMAIN
from .coordinator import TodoAppConfigEntry, TodoAppCoordinator
from .notices import NoticeManager, notice_store_key
from .notifier import Notifier
from .places import PlaceManager, place_store_key
from .reminders import ReminderManager, no_phone_issue_id, reminder_store_key
from .services import async_setup_services

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.TODO]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's services (once, independent of entries)."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: TodoAppConfigEntry) -> bool:
    """Set up Todo App from a config entry."""
    client = TodoAppClient(
        async_get_clientsession(hass), entry.data[CONF_URL], entry.data[CONF_API_TOKEN]
    )
    try:
        user = await client.get_me()
    except TodoAppAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except TodoAppError as err:
        raise ConfigEntryNotReady(str(err)) from err

    coordinator = TodoAppCoordinator(hass, entry, client, user)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    notifier = Notifier(hass, entry)
    for manager in (ReminderManager, PlaceManager, NoticeManager):
        await manager(hass, entry, notifier).async_start()

    # Cancelled automatically when the entry unloads.
    entry.async_create_background_task(
        hass, coordinator.async_ws_loop(), f"{DOMAIN}_websocket_{entry.entry_id}"
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: TodoAppConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: TodoAppConfigEntry) -> None:
    """Delete the saved state of the notifications and the open repair message."""
    ir.async_delete_issue(hass, DOMAIN, no_phone_issue_id(entry.entry_id))
    for key in (reminder_store_key, place_store_key, notice_store_key):
        await Store(hass, 1, key(entry.entry_id)).async_remove()
