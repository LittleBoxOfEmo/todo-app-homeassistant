"""Services: todo_app.smart_add and todo_app.set_store."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .api import TodoAppError, TodoAppNotFoundError
from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_LIST_ID,
    ATTR_LIST_NAME,
    ATTR_STATE,
    ATTR_STORE_ID,
    ATTR_TEXT,
    ATTR_USER_EMAIL,
    ATTR_ZONE,
    DOMAIN,
    SERVICE_SET_STORE,
    SERVICE_SMART_ADD,
)
from .coordinator import TodoAppCoordinator

SMART_ADD_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_TEXT): vol.All(cv.string, vol.Length(min=1, max=2000)),
        vol.Optional(ATTR_LIST_NAME): cv.string,
        vol.Optional(ATTR_LIST_ID): cv.string,
    }
)

SET_STORE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
            vol.Optional(ATTR_ZONE): cv.string,
            vol.Optional(ATTR_STORE_ID): cv.string,
            vol.Optional(ATTR_STATE, default="enter"): vol.In(["enter", "leave"]),
            vol.Optional(ATTR_USER_EMAIL): cv.string,
        }
    ),
    cv.has_at_most_one_key(ATTR_ZONE, ATTR_STORE_ID),
)


def _coordinator(hass: HomeAssistant, call: ServiceCall) -> TodoAppCoordinator:
    """Pick the config entry: the one given, else the first loaded one."""
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if entry_id:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            raise ServiceValidationError(f"Unknown Todo App config entry {entry_id}")
        if entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(f"Todo App config entry {entry_id} is not loaded")
        return entry.runtime_data
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return entry.runtime_data
    raise ServiceValidationError("No Todo App account is set up")


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register services."""

    async def smart_add(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator(hass, call)
        try:
            result: dict[str, Any] = await coordinator.client.smart_add(
                call.data[ATTR_TEXT],
                list_id=call.data.get(ATTR_LIST_ID),
                list_name=call.data.get(ATTR_LIST_NAME),
            )
        except TodoAppNotFoundError as err:
            raise ServiceValidationError(str(err)) from err
        except TodoAppError as err:
            raise HomeAssistantError(f"smart_add failed: {err}") from err
        await coordinator.async_request_refresh()
        return {
            "list_id": result.get("list_id"),
            "list": coordinator.list_name(result.get("list_id", "")),
            "ai": result.get("ai", False),
            "tasks": [
                {
                    "id": t["id"],
                    "title": t["title"],
                    "quantity": t.get("quantity"),
                    "due_date": t.get("due_date"),
                }
                for t in result.get("tasks", [])
            ],
        }

    async def set_store(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator(hass, call)
        zone = call.data.get(ATTR_ZONE)
        store_id = call.data.get(ATTR_STORE_ID)
        state = call.data[ATTR_STATE]
        if not zone and not store_id and state == "enter":
            raise ServiceValidationError("Give a zone or store_id (or state: leave)")
        try:
            result = await coordinator.client.set_presence(
                zone=zone,
                store_id=store_id,
                state=state,
                user_email=call.data.get(ATTR_USER_EMAIL),
                source="home_assistant",
            )
        except TodoAppNotFoundError as err:
            raise ServiceValidationError(str(err)) from err
        except TodoAppError as err:
            raise HomeAssistantError(f"set_store failed: {err}") from err
        if not call.data.get(ATTR_USER_EMAIL) or call.data[
            ATTR_USER_EMAIL
        ].lower() == coordinator.user.get("email", "").lower():
            await coordinator.async_request_refresh()
        return {"store_id": result.get("store_id")}

    hass.services.async_register(
        DOMAIN,
        SERVICE_SMART_ADD,
        smart_add,
        schema=SMART_ADD_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_STORE,
        set_store,
        schema=SET_STORE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
