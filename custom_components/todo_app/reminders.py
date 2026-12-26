"""Task reminders as phone notifications with Done and Snooze buttons."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import TodoAppError, TodoAppNotFoundError
from .const import (
    ACTION_DONE,
    ACTION_SNOOZE,
    DOMAIN,
    EVENT_REMINDER,
    ISSUE_NO_PHONE,
    REMINDER_GRACE,
)
from .coordinator import TodoAppConfigEntry, TodoAppCoordinator
from .notifier import Notifier

_LOGGER = logging.getLogger(__name__)

EVENT_MOBILE_ACTION = "mobile_app_notification_action"


class ReminderManager:
    """Sends each reminder once, at its time.

    The task data stays in memory, so reminders also go out while the to-do
    server cannot be reached. Sent reminders are saved, so a restart does not
    repeat them; reminders missed during a short outage are sent late.
    """

    def __init__(self, hass: HomeAssistant, entry: TodoAppConfigEntry, notifier: Notifier) -> None:
        self.hass = hass
        self.entry = entry
        self.notifier = notifier
        self.coordinator: TodoAppCoordinator = entry.runtime_data
        self._store: Store[dict[str, str]] = Store(hass, 1, reminder_store_key(entry.entry_id))
        # task id -> reminder_at of the last reminder sent
        self._sent: dict[str, str] = {}
        self._cancel_timer: CALLBACK_TYPE | None = None

    async def async_start(self) -> None:
        self._sent = await self._store.async_load() or {}
        self.entry.async_on_unload(self.coordinator.async_add_listener(self._check))
        self.entry.async_on_unload(self.hass.bus.async_listen(EVENT_MOBILE_ACTION, self._on_action))
        self.entry.async_on_unload(self._stop_timer)
        self._check()

    @callback
    def _stop_timer(self) -> None:
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None

    def _open_reminders(self) -> dict[str, tuple[datetime, dict[str, Any], str | None]]:
        """Open tasks with a reminder: id -> (time, task, list name)."""
        out: dict[str, tuple[datetime, dict[str, Any], str | None]] = {}
        data = self.coordinator.data
        for list_id, tasks in data.tasks.items():
            for task in tasks:
                if task["done"] or not task.get("reminder_at"):
                    continue
                if when := dt_util.parse_datetime(task["reminder_at"]):
                    out[task["id"]] = (dt_util.as_utc(when), task, data.lists[list_id]["name"])
        for task in data.hidden_reminders:
            if when := dt_util.parse_datetime(task["reminder_at"]):
                out[task["id"]] = (dt_util.as_utc(when), {**task, "hidden": True}, task["list"])
        return out

    @callback
    def _check(self, _now: datetime | None = None) -> None:
        """Send what is due, remove outdated notifications, plan the next one."""
        self._stop_timer()
        now = dt_util.utcnow()
        reminders = self._open_reminders()
        self._report_missing_phone(bool(reminders or self.coordinator.data.places))
        changed = False

        # Done, deleted or moved to another time: take the notification away.
        for task_id, sent_at in list(self._sent.items()):
            current = reminders.get(task_id)
            if current is None or current[1]["reminder_at"] != sent_at:
                del self._sent[task_id]
                changed = True
                self.notifier.clear(_tag(task_id))

        upcoming: list[datetime] = []
        for task_id, (when, task, list_name) in reminders.items():
            if when > now:
                upcoming.append(when)
            elif task_id not in self._sent:
                self._sent[task_id] = task["reminder_at"]
                changed = True
                if now - when <= REMINDER_GRACE:
                    self._send(task, list_name)

        if changed:
            self._store.async_delay_save(lambda: dict(self._sent), 1)
        if upcoming:
            self._cancel_timer = async_track_point_in_utc_time(self.hass, self._check, min(upcoming))

    @callback
    def _report_missing_phone(self, has_reminders: bool) -> None:
        """Tell the user when reminders exist but no phone can get them."""
        issue_id = no_phone_issue_id(self.entry.entry_id)
        if has_reminders and not self.notifier.phones():
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_NO_PHONE,
                translation_placeholders={"account": self.entry.title},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    @callback
    def _send(self, task: dict[str, Any], list_name: str | None) -> None:
        if not task.get("hidden"):
            self.hass.bus.async_fire(
                EVENT_REMINDER,
                {
                    "config_entry_id": self.entry.entry_id,
                    "task_id": task["id"],
                    "title": task["title"],
                    "list": list_name,
                    "due_date": task.get("due_date"),
                    "reminder_at": task["reminder_at"],
                },
            )
        data = self.notifier.data(_tag(task["id"]), task["list_id"], task["id"], done=True, snooze=True)
        if task["title"] is None:
            self.notifier.send("Reminder", "From a locked list", data)
        else:
            self.notifier.send(task["title"], f"Reminder · {list_name}", data)

    # ---- buttons ----

    async def _on_action(self, event: Event) -> None:
        kind, _, rest = str(event.data.get("action", "")).partition(":")
        entry_id, _, task_id = rest.partition(":")
        if kind not in (ACTION_DONE, ACTION_SNOOZE) or entry_id != self.entry.entry_id:
            return
        try:
            if kind == ACTION_DONE:
                await self.coordinator.client.update_task(task_id, done=True)
            else:
                until = dt_util.utcnow() + timedelta(minutes=self.notifier.snooze_minutes)
                await self.coordinator.client.update_task(task_id, reminder_at=until.isoformat())
        except TodoAppNotFoundError:
            return  # deleted meanwhile
        except TodoAppError as err:
            _LOGGER.warning("Notification button failed: %s", err)
            self.notifier.send(
                "To-do app not reachable",
                "The button did not work. Try again in the app.",
                {"tag": f"{DOMAIN}_error"},
            )
            return
        await self.coordinator.async_request_refresh()


def reminder_store_key(entry_id: str) -> str:
    return f"{DOMAIN}.reminders.{entry_id}"


def no_phone_issue_id(entry_id: str) -> str:
    return f"{ISSUE_NO_PHONE}_{entry_id}"


def _tag(task_id: str) -> str:
    return f"{DOMAIN}_{task_id}"
