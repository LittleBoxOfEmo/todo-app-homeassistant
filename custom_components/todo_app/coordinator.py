"""Data coordinator: lists, tasks, stores and presence, refreshed on WebSocket pushes."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    TodoAppAuthError,
    TodoAppClient,
    TodoAppError,
    TodoAppNotFoundError,
)
from .const import (
    DOMAIN,
    EVENT_TASK_COMPLETED,
    REFRESH_DEBOUNCE_SECONDS,
    SCAN_INTERVAL,
    WS_BACKOFF_MAX,
    WS_BACKOFF_MIN,
    WS_HEARTBEAT,
)

_LOGGER = logging.getLogger(__name__)

type TodoAppConfigEntry = ConfigEntry[TodoAppCoordinator]


@dataclass
class TodoAppData:
    """Snapshot of everything the entities need."""

    lists: dict[str, dict[str, Any]] = field(default_factory=dict)
    tasks: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    stores: dict[str, dict[str, Any]] = field(default_factory=dict)
    presence: dict[str, Any] = field(default_factory=dict)
    hidden_reminders: list[dict[str, Any]] = field(default_factory=list)
    places: list[dict[str, Any]] = field(default_factory=list)
    notices: list[dict[str, Any]] = field(default_factory=list)
    last_notice: int | None = None


class TodoAppCoordinator(DataUpdateCoordinator[TodoAppData]):
    """Fetches all lists and their tasks; listens to the server WebSocket."""

    config_entry: TodoAppConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: TodoAppConfigEntry,
        client: TodoAppClient,
        user: dict[str, Any],
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=REFRESH_DEBOUNCE_SECONDS, immediate=False
            ),
        )
        self.client = client
        self.user = user
        # Messages up to this one were sent (None: first contact).
        self.last_notice: int | None = None
        # task id -> done flag from the previous refresh (None before the first one).
        self._done: dict[str, bool] | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self.ws_connected = False

    # ---- polling ----

    async def _async_update_data(self) -> TodoAppData:
        try:
            self.user, lists, stores, presence, extra = await asyncio.gather(
                self.client.get_me(),  # the linked Home Assistant users can change
                self.client.get_lists(),
                self.client.get_stores(),
                self.client.get_presence(),
                self.client.get_home_assistant(self.last_notice),
            )
            results = await asyncio.gather(
                *(self.client.get_tasks(lst["id"]) for lst in lists),
                return_exceptions=True,
            )
        except TodoAppAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except TodoAppError as err:
            raise UpdateFailed(str(err)) from err

        data = TodoAppData(
            stores={s["id"]: s for s in stores},
            presence=presence or {},
            hidden_reminders=extra["hidden_reminders"],
            places=extra.get("places", []),
            notices=extra.get("notices", []),
            last_notice=extra.get("last_notice"),
        )
        for lst, res in zip(lists, results, strict=True):
            if isinstance(res, TodoAppNotFoundError):
                continue  # list deleted between the two calls
            if isinstance(res, TodoAppAuthError):
                raise ConfigEntryAuthFailed(str(res)) from res
            if isinstance(res, BaseException):
                raise UpdateFailed(str(res)) from res
            data.lists[lst["id"]] = lst
            data.tasks[lst["id"]] = res

        self._fire_completed_events(data)
        return data

    @callback
    def _fire_completed_events(self, data: TodoAppData) -> None:
        """Fire an event for each task that went from open to done since last refresh."""
        done = {t["id"]: bool(t["done"]) for tasks in data.tasks.values() for t in tasks}
        previous = self._done
        self._done = done
        if previous is None:
            return
        for list_id, tasks in data.tasks.items():
            for task in tasks:
                if task["done"] and previous.get(task["id"]) is False:
                    self.hass.bus.async_fire(
                        EVENT_TASK_COMPLETED,
                        {
                            "config_entry_id": self.config_entry.entry_id,
                            "list": data.lists[list_id]["name"],
                            "list_id": list_id,
                            "title": task["title"],
                            "task_id": task["id"],
                        },
                    )

    # ---- helpers for entities ----

    def list_name(self, list_id: str) -> str | None:
        lst = self.data.lists.get(list_id) if self.data else None
        return lst["name"] if lst else None

    def current_store(self) -> dict[str, Any] | None:
        if not self.data:
            return None
        store_id = self.data.presence.get("store_id")
        return self.data.stores.get(store_id) if store_id else None

    # ---- live updates ----

    async def async_ws_loop(self) -> None:
        """Keep a WebSocket open; refresh on "changed". Runs until cancelled."""
        backoff = WS_BACKOFF_MIN
        while True:
            try:
                self._ws = await self.client.ws_connect(heartbeat=WS_HEARTBEAT)
            except TodoAppError as err:
                _LOGGER.debug("WebSocket connect failed (%s); retry in %ss", err, backoff)
            else:
                try:
                    if await self._ws_read(self._ws):
                        backoff = WS_BACKOFF_MIN
                except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                    _LOGGER.debug("WebSocket error: %s", err)
                finally:
                    self.ws_connected = False
                    if not self._ws.closed:
                        await self._ws.close()
                    self._ws = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, WS_BACKOFF_MAX)

    async def _ws_read(self, ws: aiohttp.ClientWebSocketResponse) -> bool:
        """Read until the socket closes. Returns True if the server greeted us."""
        greeted = False
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                if msg.type == aiohttp.WSMsgType.ERROR:
                    break
                continue
            if msg.data == "pong":
                continue
            try:
                payload = json.loads(msg.data)
            except ValueError:
                continue
            kind = payload.get("type")
            if kind == "hello":
                greeted = True
                self.ws_connected = True
                _LOGGER.debug("WebSocket connected to %s", self.client.base_url)
                # Catch up on anything missed while disconnected.
                await self.async_request_refresh()
            elif kind == "changed":
                await self.async_request_refresh()
            elif kind == "presence" and self.data is not None:
                self.data.presence = {
                    **self.data.presence,
                    "store_id": payload.get("store_id"),
                    "source": payload.get("source"),
                }
                self.async_update_listeners()
        if ws.close_code == 4401:
            _LOGGER.warning("Todo App server rejected the token on the WebSocket")
        return greeted

    async def async_shutdown(self) -> None:
        await super().async_shutdown()
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
