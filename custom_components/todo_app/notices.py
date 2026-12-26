"""Messages about shared lists: "assigned to you" and "done"."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import TodoAppConfigEntry, TodoAppCoordinator
from .notifier import Notifier

# After a long outage, old messages are not sent any more.
MAX_AGE = timedelta(hours=24)


class NoticeManager:
    """Sends every message of the server once; remembers the last one."""

    def __init__(self, hass: HomeAssistant, entry: TodoAppConfigEntry, notifier: Notifier) -> None:
        self.entry = entry
        self.notifier = notifier
        self.coordinator: TodoAppCoordinator = entry.runtime_data
        self._store: Store[dict[str, int]] = Store(hass, 1, notice_store_key(entry.entry_id))

    async def async_start(self) -> None:
        saved = await self._store.async_load()
        self.entry.async_on_unload(self.coordinator.async_add_listener(self._check))
        if saved:
            self.coordinator.last_notice = saved["last"]
            # What happened while Home Assistant was off.
            await self.coordinator.async_request_refresh()
        else:
            self._check()

    @callback
    def _check(self) -> None:
        data = self.coordinator.data
        last = self.coordinator.last_notice
        if data.last_notice is None or data.last_notice == last:
            return
        self.coordinator.last_notice = data.last_notice
        self._store.async_delay_save(lambda: {"last": self.coordinator.last_notice or 0}, 1)
        if last is None:
            return  # the first contact: nothing old
        now = dt_util.utcnow()
        done: dict[str, list[dict[str, Any]]] = {}
        for n in data.notices:
            when = dt_util.parse_datetime(n["at"])
            if n["id"] <= last or when is None or now - when > MAX_AGE:
                continue
            if n["kind"] == "assigned":
                self._send_one(n, "Assigned to you by", button=True)
            elif n["kind"] == "done":
                done.setdefault(n["actor"] or "Somebody", []).append(n)
        for actor, notices in done.items():
            if len(notices) == 1:
                self._send_one(notices[0], "Done by")
                continue
            # Several at once are one message.
            titles = [f"• {n['title']}" for n in notices if n["title"] is not None]
            locked = len(notices) - len(titles)
            if locked:
                titles.append(f"• {locked} from a locked list")
            self.notifier.send(
                f"{actor} finished {len(notices)} tasks",
                "\n".join(titles),
                self.notifier.data(f"{DOMAIN}_done_{notices[-1]['task_id']}", notices[-1]["list_id"]),
            )

    @callback
    def _send_one(self, n: dict[str, Any], text: str, *, button: bool = False) -> None:
        data = self.notifier.data(f"{DOMAIN}_{n['kind']}_{n['task_id']}", n["list_id"], n["task_id"], done=button)
        who = f"{text} {n['actor'] or 'somebody'}"
        if n["title"] is None:
            self.notifier.send("Task in a locked list", who, data)
        else:
            self.notifier.send(n["title"], f"{who} · {n['list']}", data)


def notice_store_key(entry_id: str) -> str:
    return f"{DOMAIN}.notices.{entry_id}"
