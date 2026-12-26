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
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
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
        self.hidden: list[dict[str, Any]] = []
        self.places: list[dict[str, Any]] = []
        self.notices: list[dict[str, Any]] = []
        self.last_notice = 0
        self.lists: list[dict[str, Any]] = [{"id": "L", "name": "Home", "type": "basic"}]
        self.stores: list[dict[str, Any]] = []
        self.presence = AsyncMock()
        self.zones = AsyncMock()
        self.place_sent = AsyncMock(side_effect=self._place_sent)
        self.user: dict[str, Any] = {"id": "u", "name": "A", "email": "a@example.com"}
        self.update = AsyncMock(side_effect=self._update)

    def extra(self, after: int | None) -> dict[str, Any]:
        new = [] if after is None else [n for n in self.notices if n["id"] > after]
        return deepcopy(
            {"hidden_reminders": self.hidden, "places": self.places, "notices": new, "last_notice": self.last_notice}
        )

    async def _place_sent(self, task_id: str) -> None:
        next(p for p in self.places if p["id"] == task_id)["sent_at"] = iso(timedelta())

    async def _update(self, task_id: str, **fields: Any) -> dict[str, Any]:
        task = next(t for t in self.tasks if t["id"] == task_id)
        task.update(fields)
        return task


@pytest.fixture
def server():
    srv = Server()

    async def never(*_a: Any, **_k: Any) -> None:
        await asyncio.Event().wait()

    async def tasks(list_id: str, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return deepcopy([t for t in srv.tasks if t["list_id"] == list_id])

    with (
        patch(f"{CLIENT}.get_me", side_effect=lambda: dict(srv.user)),
        patch(f"{CLIENT}.get_lists", side_effect=lambda: deepcopy(srv.lists)),
        patch(f"{CLIENT}.get_tasks", side_effect=tasks) as get_tasks,
        patch(f"{CLIENT}.get_stores", side_effect=lambda: deepcopy(srv.stores)),
        patch(f"{CLIENT}.get_presence", return_value={"store_id": None}),
        patch(f"{CLIENT}.get_home_assistant", side_effect=srv.extra),
        patch(f"{CLIENT}.set_presence", srv.presence),
        patch(f"{CLIENT}.put_zones", srv.zones),
        patch(f"{CLIENT}.place_sent", srv.place_sent),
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


async def add_phone(hass: HomeAssistant, name: str, user_id: str, push: bool = True) -> None:
    """Add a real mobile_app entry; its notify service is then replaced by a mock."""
    app_data = {"push_token": "x", "push_url": "https://example.com/push"} if push else {}
    phone = MockConfigEntry(
        domain="mobile_app", title=name, unique_id=name,
        data={
            "app_data": app_data, "app_id": "io.test", "app_name": "Test", "app_version": "1",
            "device_id": name, "device_name": name, "manufacturer": "T", "model": "M", "os_name": "OS",
            "os_version": "1", "supports_encryption": False, "user_id": user_id, "webhook_id": f"hook-{name}",
        },
    )
    phone.add_to_hass(hass)
    assert await hass.config_entries.async_setup(phone.entry_id)
    await hass.async_block_till_done()


async def test_finds_the_phones_of_the_person(hass: HomeAssistant, server: Server, freezer: Any) -> None:
    assert await async_setup_component(hass, "mobile_app", {})
    await add_phone(hass, "ann phone", "ha-ann")
    await add_phone(hass, "ann tablet", "ha-ann")
    await add_phone(hass, "ann silent", "ha-ann", push=False)
    await add_phone(hass, "ben phone", "ha-ben")
    calls = {
        n: async_mock_service(hass, "notify", f"mobile_app_{n}") for n in ("ann_phone", "ann_tablet", "ben_phone")
    }
    hass.data["frontend_panels"] = {"app": object(), "local_todo_app": object()}
    issue = ("todo_app", "no_phone_E")

    # Two people have phones and the account is not linked: nobody gets it, but the user is told.
    server.tasks = [make_task("a", iso(timedelta(minutes=5)))]
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="E", unique_id="u", data={CONF_URL: "http://local-todo-app:8790", CONF_API_TOKEN: "t"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(*issue)

    # Opening the app from the sidebar links the account; no reload is needed.
    server.user["ha_user_ids"] = ["ha-ann"]
    await refresh(hass, entry)
    assert ir.async_get(hass).async_get_issue(*issue) is None
    await pass_time(hass, freezer, timedelta(minutes=6))
    assert {n: titles(c) for n, c in calls.items()} == {"ann_phone": ["Task a"], "ann_tablet": ["Task a"], "ben_phone": []}
    assert calls["ann_phone"][0].data["data"]["url"] == "/app/local_todo_app/list/L/task/a"

    # A selection by hand wins.
    hass.config_entries.async_update_entry(entry, options={"notify": ["mobile_app_ann_tablet"], "open_path": "/lovelace/0"})
    server.tasks.append(make_task("b", iso(timedelta(minutes=5))))
    await refresh(hass, entry)
    await pass_time(hass, freezer, timedelta(minutes=6))
    assert titles(calls["ann_phone"]) == ["Task a"]
    assert titles(calls["ann_tablet"]) == ["Task a", "Task b"]
    assert calls["ann_tablet"][-1].data["data"]["url"] == "/lovelace/0"


async def test_separate_server_with_one_person(hass: HomeAssistant, server: Server) -> None:
    assert await async_setup_component(hass, "mobile_app", {})
    await add_phone(hass, "ann phone", "ha-ann")
    calls = async_mock_service(hass, "notify", "mobile_app_ann_phone")
    server.tasks = [make_task("a", iso(timedelta(minutes=-1)))]
    await start(hass, notify=[])
    assert titles(calls) == ["Task a"]
    assert "url" not in calls[0].data["data"]


async def test_hidden_and_locked_lists(hass: HomeAssistant, server: Server, freezer: Any) -> None:
    calls = async_mock_service(hass, "notify", PHONE)
    events = async_capture_events(hass, "todo_app_reminder")
    at = iso(timedelta(minutes=5))
    server.hidden = [
        {"id": "h", "list_id": "H", "title": "Gift", "list": "Surprise", "reminder_at": at},
        {"id": "p", "list_id": "P", "title": None, "list": None, "reminder_at": at},
    ]
    entry = await start(hass)
    await pass_time(hass, freezer, timedelta(minutes=6))
    assert [(c.data["title"], c.data["message"]) for c in calls] == [
        ("Gift", "Reminder · Surprise"),
        ("Reminder", "From a locked list"),
    ]
    assert not events  # the event would show the titles in Home Assistant
    server.hidden = []
    await refresh(hass, entry)
    assert sorted(cleared(calls)) == ["todo_app_h", "todo_app_p"]
