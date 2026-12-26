"""Reminders at a place, and the shopping list on arrival at a store."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from homeassistant.const import ATTR_FRIENDLY_NAME, EVENT_STATE_CHANGED, STATE_HOME, STATE_NOT_HOME, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store

from . import phones
from .api import TodoAppError, TodoAppNotFoundError
from .const import DOMAIN, LIST_TYPE_GROCERY, STORE_DWELL_SECONDS
from .coordinator import TodoAppConfigEntry, TodoAppCoordinator
from .notifier import Notifier

_LOGGER = logging.getLogger(__name__)

MAX_ITEMS = 25
STORE_TAG = f"{DOMAIN}_store"


class PlaceManager:
    """Follows the zones of the account's person.

    - A reminder "when I arrive at / leave a place" is sent once.
    - Some minutes after the arrival at a store, one notification shows the open
      grocery items. It goes away when the person leaves or everything is done.

    The zones are saved, so a move during a restart is noticed afterwards.
    """

    def __init__(self, hass: HomeAssistant, entry: TodoAppConfigEntry, notifier: Notifier) -> None:
        self.hass = hass
        self.entry = entry
        self.notifier = notifier
        self.coordinator: TodoAppCoordinator = entry.runtime_data
        self._store: Store[dict[str, Any]] = Store(hass, 1, place_store_key(entry.entry_id))
        self._zones: set[str] | None = None  # None: not known yet
        self._sent: dict[str, str] = {}  # task id -> place; sent, but the server does not show it yet
        self._reporting: set[str] = set()
        self._shown: set[str] = set()  # tasks with a place notification on the phone
        self._at_store: str | None = None  # after the waiting time
        self._items_shown = False
        self._dwell: CALLBACK_TYPE | None = None
        self._dwell_store: str | None = None
        self._zone_timer: CALLBACK_TYPE | None = None
        self._zones_sent: list[dict[str, str]] | None = None

    async def async_start(self) -> None:
        saved = await self._store.async_load() or {}
        self._zones = set(saved["zones"]) if saved.get("zones") is not None else None
        self._sent = saved.get("sent", {})
        self._shown = set(saved.get("shown", []))
        self._at_store = saved.get("at_store")
        self._items_shown = saved.get("items_shown", False)

        @callback
        def relevant(data: EventStateChangedData) -> bool:
            return data["entity_id"].startswith(("person.", "zone."))

        self.entry.async_on_unload(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._on_state, relevant))
        self.entry.async_on_unload(self.coordinator.async_add_listener(self._update))
        self.entry.async_on_unload(self._stop)
        self._plan_zones()
        self._update()

    @callback
    def _stop(self) -> None:
        self._cancel_dwell()
        if self._zone_timer:
            self._zone_timer()
            self._zone_timer = None

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(
            lambda: {
                "zones": None if self._zones is None else sorted(self._zones),
                "sent": dict(self._sent),
                "shown": sorted(self._shown),
                "at_store": self._at_store,
                "items_shown": self._items_shown,
            },
            1,
        )

    @callback
    def _on_state(self, event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"].startswith("zone."):
            self._plan_zones()
        else:
            self._update()

    # ---- the person ----

    @callback
    def _person(self) -> State | None:
        users = phones.owners(self.hass, self.coordinator.user)
        for state in self.hass.states.async_all("person"):
            if state.attributes.get("user_id") in users:
                return state
        return None

    @callback
    def _current_zones(self) -> set[str] | None:
        """Return the zones the person is in now; None when that is not known."""
        person = self._person()
        if person is None or person.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        zones = set(person.attributes.get("in_zones") or ())
        if not zones:  # an older Home Assistant or a tracker without zones: only the state
            if person.state == STATE_HOME:
                zones.add("zone.home")
            elif person.state != STATE_NOT_HOME:
                zones.update(z["id"] for z in self._all_zones() if z["name"] == person.state)
        return zones

    @callback
    def _update(self) -> None:
        zones = self._current_zones()
        if zones is not None and zones != self._zones:
            before, self._zones = self._zones, zones
            self._save()
            if before is not None:
                self._moved(entered=zones - before, left=before - zones)
        self._check_sent()
        self._check_store()

    # ---- reminders at a place ----

    @callback
    def _moved(self, entered: set[str], left: set[str]) -> None:
        for place in self.coordinator.data.places:
            key = _place_key(place)
            if place["sent_at"] or self._sent.get(place["id"]) == key:
                continue
            if place["zone"] not in (entered if place["event"] == "enter" else left):
                continue
            self._sent[place["id"]] = key
            self._shown.add(place["id"])
            self._save()
            where = f"{'Left' if place['event'] == 'leave' else 'Arrived at'} {place['zone_name'] or place['zone']}"
            data = self.notifier.data(_place_tag(place["id"]), place["list_id"], place["id"], done=True, snooze=True)
            if place["title"] is None:
                self.notifier.send("Reminder", f"{where} · From a locked list", data)
            else:
                self.notifier.send(place["title"], f"{where} · {place['list']}", data)

    @callback
    def _check_sent(self) -> None:
        """Take notifications of finished tasks away; tell the server again what was sent."""
        places = {p["id"]: p for p in self.coordinator.data.places}
        for task_id in [t for t in self._shown if t not in places]:
            self._shown.discard(task_id)
            self.notifier.clear(_place_tag(task_id))
            self._save()
        for task_id, key in list(self._sent.items()):
            place = places.get(task_id)
            if place is None or place["sent_at"] or _place_key(place) != key:
                del self._sent[task_id]
                self._save()
            elif task_id not in self._reporting:
                self._report_sent(task_id)

    @callback
    def _report_sent(self, task_id: str) -> None:
        self._reporting.add(task_id)

        async def report() -> None:
            try:
                await self.coordinator.client.place_sent(task_id)
            except TodoAppNotFoundError:
                pass
            except TodoAppError as err:
                # The next refresh tries again; _sent stops a second notification.
                _LOGGER.debug("Could not report the sent reminder: %s", err)
            finally:
                self._reporting.discard(task_id)

        self.entry.async_create_task(self.hass, report(), f"{DOMAIN} place sent")

    # ---- shopping at a store ----

    @callback
    def _store_here(self) -> dict[str, Any] | None:
        if not self._zones:
            return None
        names = {z["name"].casefold(): z["id"] for z in self._all_zones()}
        for store in self.coordinator.data.stores.values():
            if (store.get("ha_zone") or names.get(store["name"].casefold())) in self._zones:
                return store
        return None

    @callback
    def _cancel_dwell(self) -> None:
        if self._dwell:
            self._dwell()
        self._dwell = self._dwell_store = None

    @callback
    def _check_store(self) -> None:
        store = self._store_here()
        here = store["id"] if store else None
        if self._at_store and self._at_store != here:
            self._presence(self._at_store, "leave")
            if self._items_shown:
                self.notifier.clear(STORE_TAG)
            self._at_store, self._items_shown = None, False
            self._save()
        if self._dwell_store != here:
            self._cancel_dwell()
        if here and self._at_store != here and not self._dwell:
            self._dwell_store = here
            self._dwell = async_call_later(self.hass, STORE_DWELL_SECONDS, self._arrived)
        elif store and self._at_store == here:
            self._show_items(store)

    @callback
    def _arrived(self, _now: Any) -> None:
        self._dwell = None
        self._at_store, self._dwell_store = self._dwell_store, None
        self._items_shown = False
        self._save()
        if self._at_store:
            self._presence(self._at_store, "enter")
        self._check_store()

    @callback
    def _show_items(self, store: Mapping[str, Any]) -> None:
        data = self.coordinator.data
        lists = []
        for list_id, lst in data.lists.items():
            if lst["type"] != LIST_TYPE_GROCERY:
                continue
            if items := [t for t in data.tasks[list_id] if not t["done"]]:
                lists.append((lst, items))
        total = sum(len(items) for _lst, items in lists)
        if not total:
            if self._items_shown:
                self.notifier.clear(STORE_TAG)
                self._items_shown = False
                self._save()
            return
        if self._items_shown:
            return  # once per visit
        self._items_shown = True
        self._save()
        lists.sort(key=lambda x: -len(x[1]))
        lines: list[str] = []
        count = 0
        for lst, items in lists:
            if len(lists) > 1 and count < MAX_ITEMS:
                lines.append(f"{lst['name']}:")
            for item in items[: MAX_ITEMS - count]:
                count += 1
                lines.append(f"• {item['title']}" + (f" ({item['quantity']})" if item.get("quantity") else ""))
        if total > count:
            lines.append(f"… and {total - count} more")
        self.notifier.send(
            f"{store['name']} · {total} item{'' if total == 1 else 's'}",
            "\n".join(lines),
            self.notifier.data(STORE_TAG, lists[0][0]["id"]),
        )

    @callback
    def _presence(self, store_id: str, state: str) -> None:
        """Tell the app, so that the lists sort by the aisles of this store."""

        async def report() -> None:
            try:
                if state == "leave":
                    # The app may show another store, chosen by hand: keep that one.
                    if (await self.coordinator.client.get_presence()).get("store_id") == store_id:
                        await self.coordinator.client.set_presence(clear_store=True, source="home_assistant")
                else:
                    await self.coordinator.client.set_presence(store_id=store_id, source="home_assistant")
            except TodoAppError as err:
                _LOGGER.debug("Could not set the store: %s", err)

        self.entry.async_create_task(self.hass, report(), f"{DOMAIN} presence")

    # ---- the zones for the app ----

    @callback
    def _all_zones(self) -> list[dict[str, str]]:
        return [
            {"id": s.entity_id, "name": str(s.attributes.get(ATTR_FRIENDLY_NAME) or s.entity_id)}
            for s in self.hass.states.async_all("zone")
        ]

    @callback
    def _plan_zones(self) -> None:
        """Send the zones to the app soon; several changes come together at start-up."""
        if self._zone_timer or self._all_zones() == self._zones_sent:
            return

        async def send(_now: Any) -> None:
            self._zone_timer = None
            zones = self._all_zones()
            if not zones or zones == self._zones_sent:
                return
            try:
                await self.coordinator.client.put_zones(zones)
            except TodoAppError as err:
                _LOGGER.debug("Could not send the zones: %s", err)
            else:
                self._zones_sent = zones

        self._zone_timer = async_call_later(self.hass, 5, send)


def place_store_key(entry_id: str) -> str:
    return f"{DOMAIN}.places.{entry_id}"


def _place_key(place: Mapping[str, Any]) -> str:
    return f"{place['event']} {place['zone']}"


def _place_tag(task_id: str) -> str:
    return f"{DOMAIN}_place_{task_id}"
