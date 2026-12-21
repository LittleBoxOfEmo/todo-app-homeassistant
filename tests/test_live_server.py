"""End-to-end tests against a real Todo App server (skipped unless configured).

    TODO_APP_TEST_URL=http://127.0.0.1:8795 \
    TODO_APP_TEST_TOKEN=tda_... \
    TODO_APP_TEST_DEVICE_TOKEN=... \
    pytest tests/test_live_server.py

The device token is used to create/delete a list through /api/sync, to check
that list entities appear and disappear dynamically. The server must have a
grocery list. Only 127.0.0.1 is reachable from pytest-homeassistant tests.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
import time
import uuid

import pytest

from homeassistant.const import CONF_API_TOKEN, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.todo_app.api import TodoAppClient
from custom_components.todo_app.const import DOMAIN, EVENT_TASK_COMPLETED

URL = os.environ.get("TODO_APP_TEST_URL")
TOKEN = os.environ.get("TODO_APP_TEST_TOKEN")
DEVICE_TOKEN = os.environ.get("TODO_APP_TEST_DEVICE_TOKEN")

pytestmark = pytest.mark.skipif(not (URL and TOKEN), reason="no live server configured")


async def wait_for(cond: Callable[[], bool], timeout: float = 8.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.1)


async def sync_push(hass: HomeAssistant, change: dict) -> None:
    session = async_get_clientsession(hass)
    async with session.post(
        f"{URL}/api/sync",
        json={"since": 0, "changes": [change]},
        headers={"Authorization": f"Bearer {DEVICE_TOKEN}"},
    ) as resp:
        assert resp.status == 200, await resp.text()


async def test_live(hass: HomeAssistant, hass_ws_client) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="live", data={CONF_URL: URL, CONF_API_TOKEN: TOKEN}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    client = TodoAppClient(async_get_clientsession(hass), URL, TOKEN)
    registry = er.async_get(hass)

    grocery_id = next(i for i, l in coordinator.data.lists.items() if l["type"] == "grocery")
    todo_id = registry.async_get_entity_id("todo", DOMAIN, f"live_{grocery_id}")
    open_sensor = registry.async_get_entity_id("sensor", DOMAIN, f"live_{grocery_id}_open")
    due_sensor = registry.async_get_entity_id("sensor", DOMAIN, "live_due_today")
    store_sensor = registry.async_get_entity_id("sensor", DOMAIN, "live_current_store")
    assert todo_id and open_sensor and due_sensor and store_sensor
    await wait_for(lambda: coordinator.ws_connected)

    async def items() -> list[dict]:
        resp = await hass.services.async_call(
            "todo", "get_items", {"status": ["needs_action", "completed"]},
            target={"entity_id": todo_id}, blocking=True, return_response=True,
        )
        return resp[todo_id]["items"]

    # Create: grocery quantity is shown in the summary.
    today = dt_util.now().date().isoformat()
    await hass.services.async_call(
        "todo", "add_item",
        {"item": "3 apples", "due_date": today, "description": "red ones"},
        target={"entity_id": todo_id}, blocking=True,
    )
    item = next(i for i in await items() if i["summary"].startswith("apples"))
    assert item["summary"] == "apples (3)"
    assert item["due"] == today and item["description"] == "red ones"
    assert item["status"] == "needs_action"
    uid = item["uid"]
    assert int(hass.states.get(due_sensor).state) >= 1
    assert hass.states.get(open_sensor).state == hass.states.get(todo_id).state

    # Rename keeps the quantity out of the title.
    await hass.services.async_call(
        "todo", "update_item",
        {"item": uid, "rename": "green apples (3)", "description": None},
        target={"entity_id": todo_id}, blocking=True,
    )
    task = next(t for t in await client.get_tasks(grocery_id) if t["id"] == uid)
    assert task["title"] == "green apples" and task["quantity"] == "3" and task["note"] is None

    # Completing fires the event.
    events = []
    hass.bus.async_listen(EVENT_TASK_COMPLETED, events.append)
    await hass.services.async_call(
        "todo", "update_item", {"item": uid, "status": "completed"},
        target={"entity_id": todo_id}, blocking=True,
    )
    await hass.async_block_till_done()
    assert len(events) == 1
    assert events[0].data["task_id"] == uid
    assert events[0].data["title"] == "green apples"
    assert events[0].data["list"] == coordinator.data.lists[grocery_id]["name"]

    # A change made elsewhere arrives over the WebSocket.
    ext = await client.create_task(grocery_id, "external pears")
    await wait_for(lambda: any(t["id"] == ext["id"] for t in coordinator.data.tasks[grocery_id]))
    open_count = sum(1 for t in coordinator.data.tasks[grocery_id] if not t["done"])
    await hass.async_block_till_done()
    assert hass.states.get(open_sensor).state == str(open_count)
    assert hass.states.get(todo_id).state == str(open_count)

    # Move (via the frontend's WebSocket command), then delete.
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id(
        {"type": "todo/item/move", "entity_id": todo_id, "uid": ext["id"]}
    )
    assert (await ws.receive_json())["success"]
    open_ids = [t["id"] for t in await client.get_tasks(grocery_id, include_done=False)]
    assert open_ids[0] == ext["id"]
    last = open_ids[-1]
    await ws.send_json_auto_id(
        {"type": "todo/item/move", "entity_id": todo_id, "uid": ext["id"], "previous_uid": last}
    )
    assert (await ws.receive_json())["success"]
    open_ids = [t["id"] for t in await client.get_tasks(grocery_id, include_done=False)]
    assert open_ids[-1] == ext["id"] or len(open_ids) == 1
    await hass.services.async_call(
        "todo", "remove_item", {"item": [uid, ext["id"]]},
        target={"entity_id": todo_id}, blocking=True,
    )
    assert not {uid, ext["id"]} & {t["id"] for t in await client.get_tasks(grocery_id)}

    # Services.
    resp = await hass.services.async_call(
        DOMAIN, "smart_add", {"text": "kiwi, plums and figs", "list_name": "groc"},
        blocking=True, return_response=True,
    )
    assert resp["list_id"] == grocery_id
    assert [t["title"] for t in resp["tasks"]] == ["kiwi", "plums", "figs"]
    for t in resp["tasks"]:
        await client.delete_task(t["id"])
    await hass.services.async_call(DOMAIN, "set_store", {"state": "leave"}, blocking=True)
    await wait_for(lambda: hass.states.get(store_sensor).state == "none")

    # New lists add entities; deleted lists remove them.
    if DEVICE_TOKEN:
        list_id = str(uuid.uuid4())
        await sync_push(hass, {"table": "list", "id": list_id, "ts": int(time.time() * 1000),
                               "fields": {"name": "Chores", "type": "basic"}})
        await wait_for(lambda: registry.async_get_entity_id("todo", DOMAIN, f"live_{list_id}") is not None)
        new_todo = registry.async_get_entity_id("todo", DOMAIN, f"live_{list_id}")
        await hass.async_block_till_done()
        assert hass.states.get(new_todo).state == "0"
        assert registry.async_get_entity_id("sensor", DOMAIN, f"live_{list_id}_open")
        await sync_push(hass, {"table": "list", "id": list_id, "ts": int(time.time() * 1000) + 1,
                               "deleted": True})
        await wait_for(lambda: registry.async_get_entity_id("todo", DOMAIN, f"live_{list_id}") is None)
        await hass.async_block_till_done()
        assert hass.states.get(new_todo) is None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
