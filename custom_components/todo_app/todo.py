"""To-do list entities: one per server list."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from homeassistant.components.todo import (
    TodoItem,
    TodoItemStatus,
    TodoListEntity,
    TodoListEntityFeature,
)
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .api import TodoAppError
from .const import LIST_TYPE_GROCERY
from .coordinator import TodoAppConfigEntry, TodoAppCoordinator
from .entity import TodoAppListEntity, async_track_lists

PARALLEL_UPDATES = 0

_HAS_COMPLETED = "completed" in getattr(TodoItem, "__dataclass_fields__", {})


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TodoAppConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_track_lists(
        hass,
        entry,
        async_add_entities,
        Platform.TODO,
        lambda coordinator, list_id: [TodoAppTodoList(coordinator, list_id)],
    )


def display_summary(task: dict[str, Any], grocery: bool) -> str:
    """Title shown in HA; grocery items carry their quantity as "title (qty)"."""
    if grocery and task.get("quantity"):
        return f"{task['title']} ({task['quantity']})"
    return task["title"]


def title_from_summary(summary: str, task: dict[str, Any], grocery: bool) -> str:
    """Undo display_summary when HA writes a summary back."""
    summary = summary.strip()
    suffix = f" ({task.get('quantity')})"
    if grocery and task.get("quantity") and summary.endswith(suffix):
        return summary[: -len(suffix)].strip() or summary
    return summary


def _due_str(due: date | datetime | None) -> str | None:
    if due is None:
        return None
    if isinstance(due, datetime):
        due = dt_util.as_local(due).date()
    return due.isoformat()


def task_to_item(task: dict[str, Any], grocery: bool) -> TodoItem:
    due = dt_util.parse_date(task["due_date"]) if task.get("due_date") else None
    kwargs: dict[str, Any] = {}
    if _HAS_COMPLETED and task.get("done") and task.get("done_at"):
        kwargs["completed"] = dt_util.parse_datetime(task["done_at"])
    return TodoItem(
        uid=task["id"],
        summary=display_summary(task, grocery),
        status=TodoItemStatus.COMPLETED if task.get("done") else TodoItemStatus.NEEDS_ACTION,
        due=due,
        description=task.get("note") or None,
        **kwargs,
    )


class TodoAppTodoList(TodoAppListEntity, TodoListEntity):
    """A server list as a Home Assistant to-do list."""

    _attr_supported_features = (
        TodoListEntityFeature.CREATE_TODO_ITEM
        | TodoListEntityFeature.UPDATE_TODO_ITEM
        | TodoListEntityFeature.DELETE_TODO_ITEM
        | TodoListEntityFeature.MOVE_TODO_ITEM
        | TodoListEntityFeature.SET_DUE_DATE_ON_ITEM
        | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
    )

    def __init__(self, coordinator: TodoAppCoordinator, list_id: str) -> None:
        super().__init__(coordinator, list_id, "")

    @property
    def _list(self) -> dict[str, Any] | None:
        return self.coordinator.data.lists.get(self.list_id)

    @property
    def _grocery(self) -> bool:
        lst = self._list
        return bool(lst and lst.get("type") == LIST_TYPE_GROCERY)

    @property
    def _tasks(self) -> list[dict[str, Any]]:
        return self.coordinator.data.tasks.get(self.list_id, [])

    @property
    def name(self) -> str | None:
        lst = self._list
        return lst["name"] if lst else None

    @property
    def icon(self) -> str | None:
        return "mdi:cart" if self._grocery else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        lst = self._list or {}
        return {"list_id": self.list_id, "list_type": lst.get("type")}

    @property
    def todo_items(self) -> list[TodoItem] | None:
        if self._list is None:
            return None
        grocery = self._grocery
        return [task_to_item(t, grocery) for t in self._tasks]

    def _task(self, uid: str) -> dict[str, Any]:
        for t in self._tasks:
            if t["id"] == uid:
                return t
        raise HomeAssistantError(f"Item {uid} not found in {self.name}")

    async def _call(self, coro: Any) -> Any:
        try:
            return await coro
        except TodoAppError as err:
            raise HomeAssistantError(f"Todo App: {err}") from err

    async def async_create_todo_item(self, item: TodoItem) -> None:
        await self._call(
            self.coordinator.client.create_task(
                self.list_id,
                (item.summary or "").strip(),
                note=item.description or None,
                due_date=_due_str(item.due),
            )
        )
        await self.coordinator.async_refresh()

    async def async_update_todo_item(self, item: TodoItem) -> None:
        if item.uid is None:
            raise HomeAssistantError("Item has no uid")
        task = self._task(item.uid)
        grocery = self._grocery
        patch: dict[str, Any] = {}
        if item.summary is not None:
            title = title_from_summary(item.summary, task, grocery)
            if title and title != task["title"]:
                patch["title"] = title
        note = item.description or None
        if note != (task.get("note") or None):
            patch["note"] = note
        due = _due_str(item.due)
        if due != task.get("due_date"):
            patch["due_date"] = due
        if item.status is not None:
            done = item.status == TodoItemStatus.COMPLETED
            if done != bool(task.get("done")):
                patch["done"] = done
        if not patch:
            return
        await self._call(self.coordinator.client.update_task(item.uid, **patch))
        await self.coordinator.async_refresh()

    async def async_delete_todo_items(self, uids: list[str]) -> None:
        for uid in uids:
            await self._call(self.coordinator.client.delete_task(uid))
        await self.coordinator.async_refresh()

    async def async_move_todo_item(self, uid: str, previous_uid: str | None = None) -> None:
        await self._call(self.coordinator.client.move_task(uid, previous_uid))
        await self.coordinator.async_refresh()
