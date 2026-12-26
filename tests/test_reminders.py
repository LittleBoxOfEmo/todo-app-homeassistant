"""Reminders: sent once, buttons work, cleared when done (server mocked)."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.const import CONF_API_TOKEN, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.todo_app.api import TodoAppConnectionError
from custom_components.todo_app.const import DOMAIN

PHONE = "mobile_app_test_phone"
CLIENT = "custom_components.todo_app.TodoAppClient"


def iso(delta: timedelta) -> str:
    return (dt_util.utcnow() + delta).isoformat()


def make_task(task_id: str, reminder: str | None, **extra: Any) -> dict[str, Any]:
    return {
        "id": task_id, "list_id": "L", "title": f"Task {task_id}", "note": None, "done": False,
        "due_date": None, "reminder_at": reminder, "quantity": None, "position": 0, **extra,
    }


class Server:
    """The mocked to-do server."""

    def __init__(self) -> None:
        self.tasks: list[dict[str, Any]] = []
        self.update = AsyncMock(side_effect=self._update)

    async def _update(self, task_id: str, **fields: Any) -> dict[str, Any]:
        task = next(t for t in self.tasks if t["id"] == task_id)
        task.update(fields)
        return task


@pytest.fixture
def server():
    srv = Server()

    async def never(*_a: Any, **_k: Any) -> None:
        await asyncio.Event().wait()

    async def tasks(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return deepcopy(srv.tasks)

    with (
        patch(f"{CLIENT}.get_me", return_value={"id": "u", "name": "A", "email": "a@example.com"}),
        patch(f"{CLIENT}.get_lists", return_value=[{"id": "L", "name": "Home", "type": "basic"}]),
        patch(f"{CLIENT}.get_tasks", side_effect=tasks) as get_tasks,
        patch(f"{CLIENT}.get_stores", return_value=[]),
        patch(f"{CLIENT}.get_presence", return_value={"store_id": None}),
        patch(f"{CLIENT}.update_task", srv.update),
        patch(f"{CLIENT}.ws_connect", side_effect=never),
    ):
        srv.get_tasks = get_tasks
        yield srv


async def start(hass: HomeAssistant, **options: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="u", data={CONF_URL: "http://x", CONF_API_TOKEN: "t"},
        options={"notify": [PHONE], "snooze_minutes": 60, **options},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def pass_time(hass: HomeAssistant, freezer: Any, delta: timedelta) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def titles(calls: list[Any]) -> list[str]:
    return [c.data["title"] for c in calls if "title" in c.data]


def cleared(calls: list[Any]) -> list[str]:
    return [c.data["data"]["tag"] for c in calls if c.data["message"] == "clear_notification"]


async def test_sends_once_and_done_button(hass: HomeAssistant, server: Server, freezer: Any) -> None:
    calls = async_mock_service(hass, "notify", PHONE)
    events = async_capture_events(hass, "todo_app_reminder")
    server.tasks = [make_task("a", iso(timedelta(minutes=10))), make_task("b", iso(timedelta(minutes=20)))]
    entry = await start(hass, open_path="/todo")
    assert not calls

    await pass_time(hass, freezer, timedelta(minutes=11))
    assert titles(calls) == ["Task a"]
    sent = calls[0].data
    assert sent["message"] == "Reminder · Home"
    assert sent["data"]["url"] == sent["data"]["clickAction"] == "/todo"
    assert [a["title"] for a in sent["data"]["actions"]] == ["Done", "Snooze 1 h"]
    assert events[0].data["task_id"] == "a"
    await refresh(hass, entry)
    assert len(titles(calls)) == 1

    # A button of another account is ignored.
    hass.bus.async_fire("mobile_app_notification_action", {"action": "TODO_APP_DONE:other:a"})
    hass.bus.async_fire("mobile_app_notification_action", {"action": "SOMETHING_ELSE"})
    await hass.async_block_till_done()
    server.update.assert_not_called()

    hass.bus.async_fire("mobile_app_notification_action", {"action": sent["data"]["actions"][0]["action"]})
    await hass.async_block_till_done()
    server.update.assert_called_once_with("a", done=True)
    await refresh(hass, entry)
    assert cleared(calls) == ["todo_app_a"]

    await pass_time(hass, freezer, timedelta(minutes=10))
    assert titles(calls) == ["Task a", "Task b"]


async def test_snooze(hass: HomeAssistant, server: Server, freezer: Any) -> None:
    calls = async_mock_service(hass, "notify", PHONE)
    server.tasks = [make_task("a", iso(timedelta(minutes=1)))]
    entry = await start(hass, snooze_minutes=15)
    await pass_time(hass, freezer, timedelta(minutes=2))
    snooze = calls[0].data["data"]["actions"][1]
    assert snooze["title"] == "Snooze 15 min"
    hass.bus.async_fire("mobile_app_notification_action", {"action": snooze["action"]})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    await pass_time(hass, freezer, timedelta(minutes=14))
    assert titles(calls) == ["Task a"]
    await pass_time(hass, freezer, timedelta(minutes=2))
    assert titles(calls) == ["Task a", "Task a"]


async def test_restart_outage_and_old(hass: HomeAssistant, server: Server, freezer: Any) -> None:
    calls = async_mock_service(hass, "notify", PHONE)
    server.tasks = [
        make_task("late", iso(timedelta(minutes=-30))),
        make_task("old", iso(timedelta(hours=-5))),
        make_task("done", iso(timedelta(minutes=-5)), done=True),
        make_task("next", iso(timedelta(minutes=10))),
    ]
    entry = await start(hass)
    assert titles(calls) == ["Task late"]

    # A reload does not repeat it.
    await pass_time(hass, freezer, timedelta(seconds=5))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert titles(calls) == ["Task late"]

    # The to-do server is down: the reminder still goes out; the button reports the problem.
    server.get_tasks.side_effect = TodoAppConnectionError("down")
    await refresh(hass, entry)
    await pass_time(hass, freezer, timedelta(minutes=11))
    assert titles(calls) == ["Task late", "Task next"]
    server.update.side_effect = TodoAppConnectionError("down")
    hass.bus.async_fire("mobile_app_notification_action", {"action": f"TODO_APP_DONE:{entry.entry_id}:next"})
    await hass.async_block_till_done()
    assert titles(calls)[-1] == "To-do app not reachable"


async def test_options(hass: HomeAssistant, server: Server) -> None:
    async_mock_service(hass, "notify", PHONE)
    async_mock_service(hass, "notify", "persistent_notification")
    entry = await start(hass, notify=[])
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    options = result["data_schema"].schema["notify"].config["options"]
    assert options == [{"value": PHONE, "label": "Test Phone"}]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"notify": [PHONE], "snooze_minutes": 30}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {"notify": [PHONE], "snooze_minutes": 30}
    assert await hass.config_entries.async_remove(entry.entry_id)
