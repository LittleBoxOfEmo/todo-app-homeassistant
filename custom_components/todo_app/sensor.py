"""Sensors: open tasks per list, tasks due today, current store."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.util import dt as dt_util

from .coordinator import TodoAppConfigEntry, TodoAppCoordinator
from .entity import TodoAppEntity, TodoAppListEntity, async_track_lists

PARALLEL_UPDATES = 0

STORE_NONE = "none"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TodoAppConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities([DueTodaySensor(coordinator), CurrentStoreSensor(coordinator)])
    async_track_lists(
        hass,
        entry,
        async_add_entities,
        Platform.SENSOR,
        lambda c, list_id: [OpenTasksSensor(c, list_id)],
    )


class OpenTasksSensor(TodoAppListEntity, SensorEntity):
    """Number of open tasks in one list."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "tasks"
    _attr_icon = "mdi:format-list-checks"

    def __init__(self, coordinator: TodoAppCoordinator, list_id: str) -> None:
        super().__init__(coordinator, list_id, "_open")

    @property
    def name(self) -> str:
        return f"{self.coordinator.list_name(self.list_id) or 'List'} open tasks"

    @property
    def native_value(self) -> int | None:
        tasks = self.coordinator.data.tasks.get(self.list_id)
        if tasks is None:
            return None
        return sum(1 for t in tasks if not t["done"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"list_id": self.list_id}


class DueTodaySensor(TodoAppEntity, SensorEntity):
    """Open tasks due today (Home Assistant's local date), across all lists."""

    _attr_translation_key = "due_today"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "tasks"
    _attr_icon = "mdi:calendar-today"

    def __init__(self, coordinator: TodoAppCoordinator) -> None:
        super().__init__(coordinator, "due_today")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _midnight(_now: datetime) -> None:
            self.async_write_ha_state()

        # The date changes without any data change: recompute just after midnight.
        self.async_on_remove(
            async_track_time_change(self.hass, _midnight, hour=0, minute=0, second=5)
        )

    def _open_due(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        today = dt_util.now().date().isoformat()
        due_today: list[dict[str, Any]] = []
        overdue: list[dict[str, Any]] = []
        data = self.coordinator.data
        for list_id, tasks in data.tasks.items():
            for t in tasks:
                if t["done"] or not t.get("due_date"):
                    continue
                entry = {"list": data.lists[list_id]["name"], "title": t["title"], "task_id": t["id"]}
                if t["due_date"] == today:
                    due_today.append(entry)
                elif t["due_date"] < today:
                    overdue.append({**entry, "due_date": t["due_date"]})
        return due_today, overdue

    @property
    def native_value(self) -> int:
        return len(self._open_due()[0])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        due_today, overdue = self._open_due()
        return {"tasks": due_today, "overdue_count": len(overdue), "overdue": overdue}


class CurrentStoreSensor(TodoAppEntity, SensorEntity):
    """The store the account's user is in, per server presence ("none" when not in a store)."""

    _attr_translation_key = "current_store"
    _attr_icon = "mdi:store-marker"

    def __init__(self, coordinator: TodoAppCoordinator) -> None:
        super().__init__(coordinator, "current_store")

    @property
    def native_value(self) -> str:
        store = self.coordinator.current_store()
        if store:
            return store["name"]
        if self.coordinator.data.presence.get("store_id"):
            return "unknown store"
        return STORE_NONE

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        presence = self.coordinator.data.presence
        store = self.coordinator.current_store() or {}
        return {
            "store_id": presence.get("store_id"),
            "chain": store.get("chain"),
            "ha_zone": store.get("ha_zone"),
            "source": presence.get("source"),
            "updated_at": presence.get("updated_at"),
        }
