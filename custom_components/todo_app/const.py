"""Constants for the Todo App integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "todo_app"
MANUFACTURER: Final = "Todo App"

# Fallback polling; live updates arrive over the WebSocket.
SCAN_INTERVAL: Final = timedelta(minutes=5)
# Wait this long after a "changed" message before refreshing (coalesces bursts).
REFRESH_DEBOUNCE_SECONDS: Final = 1.0
# WebSocket reconnect backoff.
WS_BACKOFF_MIN: Final = 2.0
WS_BACKOFF_MAX: Final = 300.0
WS_HEARTBEAT: Final = 30.0

EVENT_TASK_COMPLETED: Final = "todo_app_task_completed"

SERVICE_SMART_ADD: Final = "smart_add"
SERVICE_SET_STORE: Final = "set_store"

ATTR_CONFIG_ENTRY_ID: Final = "config_entry_id"
ATTR_TEXT: Final = "text"
ATTR_LIST_NAME: Final = "list_name"
ATTR_LIST_ID: Final = "list_id"
ATTR_ZONE: Final = "zone"
ATTR_STORE_ID: Final = "store_id"
ATTR_STATE: Final = "state"
ATTR_USER_EMAIL: Final = "user_email"

LIST_TYPE_GROCERY: Final = "grocery"
