"""Base entity for Todo App."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import TodoAppConfigEntry, TodoAppCoordinator


class TodoAppEntity(CoordinatorEntity[TodoAppCoordinator]):
    """Entity attached to the account device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: TodoAppCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.unique_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id or entry.entry_id)},
            name=f"Todo App {coordinator.user.get('name', '')}".strip(),
            manufacturer=MANUFACTURER,
            entry_type=DeviceEntryType.SERVICE,
            configuration_url=coordinator.client.base_url,
        )


class TodoAppListEntity(TodoAppEntity):
    """Entity bound to one server list."""

    def __init__(self, coordinator: TodoAppCoordinator, list_id: str, key: str) -> None:
        super().__init__(coordinator, f"{list_id}{key}")
        self.list_id = list_id

    @property
    def available(self) -> bool:
        return super().available and self.list_id in self.coordinator.data.lists


@callback
def async_track_lists(
    hass: HomeAssistant,
    entry: TodoAppConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    platform: str,
    factory: Callable[[TodoAppCoordinator, str], Iterable[TodoAppListEntity]],
) -> None:
    """Add entities for lists as they appear on the server; remove them when they go."""
    coordinator = entry.runtime_data
    known: dict[str, list[str]] = {}  # list id -> unique ids

    @callback
    def _sync() -> None:
        current = set(coordinator.data.lists) if coordinator.data else set()
        new_entities: list[Entity] = []
        for list_id in current - known.keys():
            ents = list(factory(coordinator, list_id))
            known[list_id] = [e.unique_id for e in ents if e.unique_id]
            new_entities.extend(ents)
        if new_entities:
            async_add_entities(new_entities)
        if coordinator.last_update_success:
            registry = er.async_get(hass)
            for list_id in set(known) - current:
                for unique_id in known.pop(list_id):
                    if entity_id := registry.async_get_entity_id(platform, DOMAIN, unique_id):
                        registry.async_remove(entity_id)

    _sync()
    entry.async_on_unload(coordinator.async_add_listener(_sync))
