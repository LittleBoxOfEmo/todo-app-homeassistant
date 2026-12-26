"""Finds the phones that get an account's reminders."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from yarl import URL

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .const import CONF_NOTIFY

MOBILE_APP = "mobile_app"


@dataclass(frozen=True)
class Phone:
    """A phone chosen by hand (service name) or found by its owner (webhook id)."""

    name: str
    service_name: str | None = None
    webhook_id: str | None = None

    @callback
    def service(self, hass: HomeAssistant) -> str:
        """Return the notify service; it may not exist yet at start-up."""
        if self.service_name:
            return self.service_name
        # Imported here: mobile_app is optional.
        from homeassistant.components.mobile_app.util import get_notify_service

        try:
            service = get_notify_service(hass, self.webhook_id or "")
        except KeyError:
            service = None
        if service is None:
            raise HomeAssistantError("the phone is not ready for notifications")
        return service


@callback
def _phones_by_user(hass: HomeAssistant) -> dict[str, list[Phone]]:
    by_user: dict[str, list[Phone]] = {}
    for device in hass.config_entries.async_entries(
        MOBILE_APP, include_ignore=False, include_disabled=False
    ):
        app_data = device.data.get("app_data") or {}
        if not ("push_url" in app_data and "push_token" in app_data) and (
            "push_websocket_channel" not in app_data
        ):
            continue  # notifications are not allowed on this phone
        by_user.setdefault(device.data["user_id"], []).append(
            Phone(name=device.title, webhook_id=device.data["webhook_id"])
        )
    return by_user


@callback
def owners(hass: HomeAssistant, user: Mapping[str, Any]) -> list[str]:
    """Return the Home Assistant users of the account (without a link: the only phone owner)."""
    if linked := user.get("ha_user_ids"):
        return list(linked)
    by_user = _phones_by_user(hass)
    return list(by_user) if len(by_user) == 1 else []


@callback
def targets(hass: HomeAssistant, entry: ConfigEntry, user: Mapping[str, Any]) -> list[Phone]:
    """Return the phones chosen in the options, otherwise the account owner's phones.

    The server knows the owner's Home Assistant user when the app is opened from
    the sidebar. Without that link, the phones are used only if they all belong to
    one person: a reminder must never go to somebody else.
    """
    if chosen := entry.options.get(CONF_NOTIFY):
        return [Phone(name=f"notify.{service}", service_name=service) for service in chosen]

    by_user = _phones_by_user(hass)
    return [phone for user_id in owners(hass, user) for phone in by_user.get(user_id, [])]


@callback
def app_page(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """Return the add-on's sidebar page (host local-todo-app = panel local_todo_app)."""
    slug = (URL(entry.data[CONF_URL]).host or "").replace("-", "_")
    panels = hass.data.get("frontend_panels", {})
    if slug not in panels:
        return None
    # The iPhone app opens every path that starts with "/local" in the browser, so
    # "/local_todo_app" does not work there. Before HA 2026.2 there is no "/app" page.
    return f"/app/{slug}" if "app" in panels else f"/{slug}"
