"""Sends notifications to the phones of an account's owner."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback

from . import phones
from .const import ACTION_DONE, ACTION_SNOOZE, CONF_OPEN_PATH, CONF_SNOOZE_MINUTES, DEFAULT_SNOOZE_MINUTES, DOMAIN
from .coordinator import TodoAppConfigEntry

_LOGGER = logging.getLogger(__name__)


class Notifier:
    """Phone notifications of one account."""

    def __init__(self, hass: HomeAssistant, entry: TodoAppConfigEntry) -> None:
        self.hass = hass
        self.entry = entry

    @callback
    def phones(self) -> list[phones.Phone]:
        return phones.targets(self.hass, self.entry, self.entry.runtime_data.user)

    @property
    def snooze_minutes(self) -> int:
        return int(self.entry.options.get(CONF_SNOOZE_MINUTES, DEFAULT_SNOOZE_MINUTES))

    @callback
    def data(
        self, tag: str, list_id: str | None = None, task_id: str | None = None, *, snooze: bool = False, done: bool = False
    ) -> dict[str, Any]:
        """Notification data: tag, link to the list or task, buttons."""
        data: dict[str, Any] = {
            "tag": tag,
            "group": DOMAIN,
            # Android: wake the phone at once, also in battery saving.
            "ttl": 0,
            "priority": "high",
        }
        # With several accounts, only the account that sent a button reacts to it.
        actions = []
        if done:
            actions.append({"action": f"{ACTION_DONE}:{self.entry.entry_id}:{task_id}", "title": "Done"})
        if snooze:
            minutes = self.snooze_minutes
            label = f"{minutes // 60} h" if minutes % 60 == 0 else f"{minutes} min"
            actions.append({"action": f"{ACTION_SNOOZE}:{self.entry.entry_id}:{task_id}", "title": f"Snooze {label}"})
        if actions:
            data["actions"] = actions
        page = phones.app_page(self.hass, self.entry)
        path = self.entry.options.get(CONF_OPEN_PATH)
        if page and list_id and (not path or path.rstrip("/") == page):
            path = f"{page}/list/{list_id}" + (f"/task/{task_id}" if task_id else "")
        if path:
            data["url"] = path  # iPhone
            data["clickAction"] = path  # Android
        return data

    @callback
    def send(self, title: str, message: str, data: dict[str, Any]) -> None:
        self._notify({"title": title, "message": message, "data": data})

    @callback
    def clear(self, tag: str) -> None:
        self._notify({"message": "clear_notification", "data": {"tag": tag}})

    @callback
    def _notify(self, payload: dict[str, Any]) -> None:
        for phone in self.phones():
            self.entry.async_create_task(
                self.hass, self._async_notify(phone, payload), f"{DOMAIN} notify {phone.name}"
            )

    async def _async_notify(self, phone: phones.Phone, payload: dict[str, Any]) -> None:
        # One phone that fails must not stop the others.
        for attempt in (1, 2, 3):
            try:
                await self.hass.services.async_call(
                    "notify", phone.service(self.hass), payload, blocking=True
                )
            except Exception as err:  # noqa: BLE001
                if attempt == 3:
                    _LOGGER.warning("Could not send to %s: %s", phone.name, err)
                    return
                # At start-up the phone's notify service may not exist yet.
                await asyncio.sleep(20)
            else:
                return
