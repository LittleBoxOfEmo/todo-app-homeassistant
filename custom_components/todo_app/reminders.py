"""Task reminders as phone notifications with Done and Snooze buttons."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import phones
from .api import TodoAppError, TodoAppNotFoundError
from .const import (
    ACTION_DONE,
    ACTION_SNOOZE,
    CONF_OPEN_PATH,
    CONF_SNOOZE_MINUTES,
    DEFAULT_SNOOZE_MINUTES,
    DOMAIN,
    EVENT_REMINDER,
    ISSUE_NO_PHONE,
    REMINDER_GRACE,
)
from .coordinator import TodoAppConfigEntry, TodoAppCoordinator

_LOGGER = logging.getLogger(__name__)

EVENT_MOBILE_ACTION = "mobile_app_notification_action"


class ReminderManager:
    """Sends each reminder once, at its time.

    The task data stays in memory, so reminders also go out while the to-do
    server cannot be reached. Sent reminders are saved, so a restart does not
    repeat them; reminders missed during a short outage are sent late.
    """

    def __init__(self, hass: HomeAssistant, entry: TodoAppConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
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
        self._report_missing_phone(bool(reminders))
        changed = False

        # Done, deleted or moved to another time: take the notification away.
        for task_id, sent_at in list(self._sent.items()):
            current = reminders.get(task_id)
            if current is None or current[1]["reminder_at"] != sent_at:
                del self._sent[task_id]
                changed = True
                self._notify({"message": "clear_notification", "data": {"tag": _tag(task_id)}})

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
        if has_reminders and not phones.targets(self.hass, self.entry, self.coordinator.user):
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
        minutes = self._snooze_minutes
        label = f"{minutes // 60} h" if minutes % 60 == 0 else f"{minutes} min"
        data: dict[str, Any] = {
            "tag": _tag(task["id"]),
            "group": DOMAIN,
            "actions": [
                {"action": self._action(ACTION_DONE, task["id"]), "title": "Done"},
                {"action": self._action(ACTION_SNOOZE, task["id"]), "title": f"Snooze {label}"},
            ],
            # Android: wake the phone at once, also in battery saving.
            "ttl": 0,
            "priority": "high",
        }
        page = phones.app_page(self.hass, self.entry)
        path = self.entry.options.get(CONF_OPEN_PATH)
        if page and (not path or path.rstrip("/") == page):
            path = f"{page}/list/{task['list_id']}/task/{task['id']}"
        if path:
            data["url"] = path  # iPhone
            data["clickAction"] = path  # Android
        if task["title"] is None:
            self._notify({"title": "Reminder", "message": "From a locked list", "data": data})
        else:
            self._notify({"title": task["title"], "message": f"Reminder · {list_name}", "data": data})

    @property
    def _snooze_minutes(self) -> int:
        return int(self.entry.options.get(CONF_SNOOZE_MINUTES, DEFAULT_SNOOZE_MINUTES))

    @callback
    def _notify(self, payload: dict[str, Any]) -> None:
        for phone in phones.targets(self.hass, self.entry, self.coordinator.user):
            self.entry.async_create_task(
                self.hass, self._async_notify(phone, payload), f"{DOMAIN} notify {phone.name}"
            )

    async def _async_notify(self, phone: phones.Phone, payload: dict[str, Any]) -> None:
        # One phone that fails must not stop the others.
        for attempt in (1, 2, 3):
            try:
                await self.hass.services.async_call(
                    "notify", phone.service(self.hass), payload, blocking=True
                )
            except Exception as err:  # noqa: BLE001
                if attempt == 3:
                    _LOGGER.warning("Could not send to %s: %s", phone.name, err)
                    return
                # At start-up the phone's notify service may not exist yet.
                await asyncio.sleep(20)
            else:
                return

    # ---- buttons ----

    def _action(self, kind: str, task_id: str) -> str:
        # With several accounts, only the account that sent it reacts.
        return f"{kind}:{self.entry.entry_id}:{task_id}"

    async def _on_action(self, event: Event) -> None:
        kind, _, rest = str(event.data.get("action", "")).partition(":")
        entry_id, _, task_id = rest.partition(":")
        if kind not in (ACTION_DONE, ACTION_SNOOZE) or entry_id != self.entry.entry_id:
            return
        try:
            if kind == ACTION_DONE:
                await self.coordinator.client.update_task(task_id, done=True)
            else:
                until = dt_util.utcnow() + timedelta(minutes=self._snooze_minutes)
                await self.coordinator.client.update_task(task_id, reminder_at=until.isoformat())
        except TodoAppNotFoundError:
            return  # deleted meanwhile
        except TodoAppError as err:
            _LOGGER.warning("Notification button failed: %s", err)
            self._notify(
                {
                    "title": "To-do app not reachable",
                    "message": "The button did not work. Try again in the app.",
                    "data": {"tag": f"{DOMAIN}_error"},
                }
            )
            return
        await self.coordinator.async_request_refresh()


def reminder_store_key(entry_id: str) -> str:
    return f"{DOMAIN}.reminders.{entry_id}"


def no_phone_issue_id(entry_id: str) -> str:
    return f"{ISSUE_NO_PHONE}_{entry_id}"


def _tag(task_id: str) -> str:
    return f"{DOMAIN}_{task_id}"
