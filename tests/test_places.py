"""Reminders at a place, the shopping list at a store, messages about shared lists."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.todo_app.api import TodoAppConnectionError

from test_reminders import PHONE, Server, cleared, iso, make_task, pass_time, refresh, server, start, titles  # noqa: F401

MIN = timedelta(minutes=1)


def go(hass: HomeAssistant, *zones: str, state: str | None = None) -> None:
    attrs = {"user_id": "ha-ann", "in_zones": list(zones)}
    hass.states.async_set("person.ann", state or ("home" if "zone.home" in zones else "not_home"), attrs)
    hass.states.async_set("person.ben", "not_home", {"user_id": "ha-ben", "in_zones": []})


def place(task_id: str, zone: str, event: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": task_id, "list_id": "L", "title": f"Task {task_id}", "list": "Home", "zone": zone,
        "zone_name": zone.removeprefix("zone.").title(), "event": event, "sent_at": None, **extra,
    }


@pytest.fixture(autouse=True)
def zones(hass: HomeAssistant, server: Server) -> None:  # noqa: F811
    server.user["ha_user_ids"] = ["ha-ann"]
    for zone in ("home", "work", "market"):
        hass.states.async_set(f"zone.{zone}", "0", {"friendly_name": zone.title()})


async def test_place_reminders(hass: HomeAssistant, server: Server, freezer: Any) -> None:  # noqa: F811
    calls = async_mock_service(hass, "notify", PHONE)
    server.places = [
        place("in", "zone.home", "enter"),
        place("out", "zone.work", "leave"),
        place("secret", "zone.home", "enter", title=None, list=None),
    ]
    go(hass, "zone.work")
    entry = await start(hass)
    assert not calls  # where the person is at the first start is not an arrival

    # Restart and lost phone signal: no false arrival.
    hass.states.async_set("person.ann", "unavailable", {"user_id": "ha-ann"})
    await hass.async_block_till_done()
    go(hass, "zone.work")
    await hass.async_block_till_done()
    assert not calls

    go(hass)
    await hass.async_block_till_done()
    assert [(c.data["title"], c.data["message"]) for c in calls] == [("Task out", "Left Work · Home")]
    server.place_sent.assert_called_once_with("out")

    # The server is down on arrival: sent anyway, once, and reported later.
    server.place_sent.side_effect = TodoAppConnectionError("down")
    go(hass, "zone.home")
    await hass.async_block_till_done()
    assert [(c.data["title"], c.data["message"]) for c in calls[1:]] == [
        ("Task in", "Arrived at Home · Home"), ("Reminder", "Arrived at Home · From a locked list"),
    ]
    assert [a["title"] for a in calls[1].data["data"]["actions"]] == ["Done", "Snooze 1 h"]
    await pass_time(hass, freezer, timedelta(seconds=5))
    assert await hass.config_entries.async_reload(entry.entry_id)
    go(hass)
    await hass.async_block_till_done()
    go(hass, "zone.home")
    await hass.async_block_till_done()
    assert len(titles(calls)) == 3
    server.place_sent.side_effect = server._place_sent
    await refresh(hass, entry)
    assert all(p["sent_at"] for p in server.places)
    await refresh(hass, entry)

    # Done: the notification goes. Set again: it is sent again.
    server.places = [place("in", "zone.home", "enter")]
    await refresh(hass, entry)
    assert sorted(cleared(calls)) == ["todo_app_place_out", "todo_app_place_secret"]
    go(hass)
    await hass.async_block_till_done()
    go(hass, "zone.home")
    await hass.async_block_till_done()
    assert titles(calls)[3:] == ["Task in"]


async def test_move_while_home_assistant_was_off(hass: HomeAssistant, server: Server, freezer: Any) -> None:  # noqa: F811
    calls = async_mock_service(hass, "notify", PHONE)
    server.places = [place("in", "zone.home", "enter")]
    go(hass)
    entry = await start(hass)
    await pass_time(hass, freezer, timedelta(seconds=6))
    server.zones.assert_called_once_with(
        [{"id": "zone.home", "name": "Home"}, {"id": "zone.work", "name": "Work"}, {"id": "zone.market", "name": "Market"}]
    )
    assert await hass.config_entries.async_unload(entry.entry_id)
    go(hass, "zone.home")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert titles(calls) == ["Task in"]


async def test_shopping(hass: HomeAssistant, server: Server, freezer: Any) -> None:  # noqa: F811
    calls = async_mock_service(hass, "notify", PHONE)
    hass.data["frontend_panels"] = {"app": object(), "x": object()}
    server.lists += [{"id": "G", "name": "Groceries", "type": "grocery"}, {"id": "H", "name": "Tools", "type": "grocery"}]
    server.tasks = [
        make_task("other", None),
        make_task("milk", None, list_id="G", title="Milk", quantity="2 l"),
        make_task("bread", None, list_id="G", title="Bread"),
        make_task("eggs", None, list_id="G", title="Eggs", done=True),
        make_task("nails", None, list_id="H", title="Nails"),
    ]
    server.stores = [{"id": "S", "name": "market", "ha_zone": None}, {"id": "W", "name": "Rimi", "ha_zone": "zone.rimi"}]
    go(hass)
    entry = await start(hass)

    # Driving past.
    go(hass, "zone.market")
    await pass_time(hass, freezer, MIN)
    go(hass)
    await pass_time(hass, freezer, 5 * MIN)
    assert not calls
    server.presence.assert_not_called()

    # An old tracker has only the state.
    go(hass, state="Market")
    await pass_time(hass, freezer, 2.1 * MIN)
    assert [(c.data["title"], c.data["message"]) for c in calls] == [
        ("market · 3 items", "Groceries:\n• Milk (2 l)\n• Bread\nTools:\n• Nails")
    ]
    assert calls[0].data["data"]["url"] == "/app/x/list/G"
    server.presence.assert_called_once_with(store_id="S", source="home_assistant")

    # Once per visit, also after a restart; gone after leaving.
    await refresh(hass, entry)
    await pass_time(hass, freezer, timedelta(seconds=5))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await pass_time(hass, freezer, 5 * MIN)
    assert len(calls) == 1
    go(hass)
    await hass.async_block_till_done()
    assert cleared(calls) == ["todo_app_store"]

    # Everything bought: gone too. Nothing to buy: nothing comes.
    go(hass, "zone.market")
    await pass_time(hass, freezer, 3 * MIN)
    assert len(titles(calls)) == 2
    for task in server.tasks:
        task["done"] = True
    await refresh(hass, entry)
    assert cleared(calls) == ["todo_app_store"] * 2
    go(hass)
    await hass.async_block_till_done()
    go(hass, "zone.market")
    await pass_time(hass, freezer, 3 * MIN)
    assert len(calls) == 4


async def test_messages(hass: HomeAssistant, server: Server, freezer: Any) -> None:  # noqa: F811
    calls = async_mock_service(hass, "notify", PHONE)
    go(hass)

    def notice(kind: str, task: str, title: str | None = "", **extra: Any) -> None:
        server.last_notice += 1
        server.notices.append({
            "id": server.last_notice, "kind": kind, "task_id": task, "list_id": "L", "at": iso(timedelta()), "actor": "Ben",
            "title": f"Task {task}" if title == "" else title, "list": "Home" if title == "" else None, **extra,
        })

    notice("done", "before")
    entry = await start(hass)
    await refresh(hass, entry)
    assert not calls

    notice("assigned", "a")
    notice("done", "b")
    await refresh(hass, entry)
    await refresh(hass, entry)
    assert [(c.data["title"], c.data["message"]) for c in calls] == [
        ("Task a", "Assigned to you by Ben · Home"), ("Task b", "Done by Ben · Home"),
    ]
    assert [a["title"] for a in calls[0].data["data"]["actions"]] == ["Done"]
    assert "actions" not in calls[1].data["data"]

    # While Home Assistant is off; too old ones are left out, several done are one.
    await pass_time(hass, freezer, timedelta(seconds=5))
    assert await hass.config_entries.async_unload(entry.entry_id)
    notice("assigned", "old", at=iso(timedelta(hours=-30)))
    notice("done", "c")
    notice("done", "d")
    notice("done", "e", None)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await pass_time(hass, freezer, timedelta(seconds=5))
    assert [(c.data["title"], c.data["message"]) for c in calls[2:]] == [
        ("Ben finished 3 tasks", "• Task c\n• Task d\n• 1 from a locked list")
    ]
