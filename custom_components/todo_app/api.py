"""Async client for the Todo App server REST API.

Depends only on aiohttp so it can also be used outside Home Assistant
(see scripts/smoke_api.py).
"""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp
from yarl import URL

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=20)


class TodoAppError(Exception):
    """Generic API error."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class TodoAppConnectionError(TodoAppError):
    """The server could not be reached."""


class TodoAppAuthError(TodoAppError):
    """The token was rejected (401)."""


class TodoAppNotFoundError(TodoAppError):
    """The resource was not found (404)."""


def normalize_url(url: str) -> str:
    """Strip whitespace and trailing slashes from a base URL."""
    return url.strip().rstrip("/")


class TodoAppClient:
    """Thin wrapper around the /api endpoints."""

    def __init__(self, session: aiohttp.ClientSession, base_url: str, token: str) -> None:
        self._session = session
        self.base_url = normalize_url(base_url)
        self._token = token.strip()

    # ---- plumbing ----

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, str] | None = None,
        auth: bool = True,
    ) -> Any:
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            async with self._session.request(
                method,
                f"{self.base_url}{path}",
                json=json,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                try:
                    data = await resp.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    data = None
                if resp.status < 400:
                    return data
                msg = (data or {}).get("error") if isinstance(data, dict) else None
                msg = msg or f"HTTP {resp.status}"
                if resp.status == 401:
                    raise TodoAppAuthError(msg, resp.status)
                if resp.status == 404:
                    raise TodoAppNotFoundError(msg, resp.status)
                raise TodoAppError(msg, resp.status)
        except TodoAppError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise TodoAppConnectionError(f"cannot reach {self.base_url}: {err}") from err

    # ---- endpoints ----

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/api/health", auth=False)

    async def get_me(self) -> dict[str, Any]:
        return await self._request("GET", "/api/me")

    async def get_lists(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/api/v1/lists")

    async def get_tasks(self, list_id: str, include_done: bool = True) -> list[dict[str, Any]]:
        return await self._request(
            "GET",
            f"/api/v1/lists/{list_id}/tasks",
            params={"include_done": "1" if include_done else "0"},
        )

    async def get_hidden_reminders(self) -> list[dict[str, Any]]:
        """Reminders of lists that are hidden from Home Assistant (title None: locked)."""
        try:
            return await self._request("GET", "/api/v1/hidden-reminders")
        except TodoAppNotFoundError:
            return []  # older server

    async def get_home_assistant(self, after: int | None) -> dict[str, Any]:
        """Hidden reminders, place reminders and the messages after the given one."""
        try:
            return await self._request(
                "GET", "/api/v1/home-assistant", params=None if after is None else {"after": str(after)}
            )
        except TodoAppNotFoundError:  # server before 1.2.0
            return {"hidden_reminders": await self.get_hidden_reminders()}

    async def place_sent(self, task_id: str) -> None:
        await self._request("POST", f"/api/v1/tasks/{task_id}/place-sent")

    async def put_zones(self, zones: list[dict[str, str]]) -> None:
        await self._request("PUT", "/api/v1/zones", json=zones)

    async def create_task(
        self,
        list_id: str,
        title: str,
        *,
        note: str | None = None,
        due_date: str | None = None,
        quantity: str | None = None,
        important: bool | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"title": title}
        if note is not None:
            body["note"] = note
        if due_date is not None:
            body["due_date"] = due_date
        if quantity is not None:
            body["quantity"] = quantity
        if important is not None:
            body["important"] = important
        return await self._request("POST", f"/api/v1/lists/{list_id}/tasks", json=body)

    async def update_task(self, task_id: str, **fields: Any) -> dict[str, Any]:
        """PATCH a task. Pass only the fields to change (None clears note/due_date/quantity)."""
        return await self._request("PATCH", f"/api/v1/tasks/{task_id}", json=fields)

    async def delete_task(self, task_id: str) -> None:
        await self._request("DELETE", f"/api/v1/tasks/{task_id}")

    async def move_task(self, task_id: str, previous_id: str | None) -> dict[str, Any]:
        return await self._request(
            "POST", f"/api/v1/tasks/{task_id}/move", json={"previous_id": previous_id}
        )

    async def smart_add(
        self, text: str, *, list_id: str | None = None, list_name: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"text": text}
        if list_id:
            body["list_id"] = list_id
        if list_name:
            body["list_name"] = list_name
        return await self._request("POST", "/api/v1/smart-add", json=body)

    async def get_stores(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/api/v1/stores")

    async def get_presence(self) -> dict[str, Any]:
        return await self._request("GET", "/api/v1/presence")

    async def set_presence(
        self,
        *,
        zone: str | None = None,
        state: str | None = None,
        store_id: str | None = None,
        user_email: str | None = None,
        source: str | None = None,
        clear_store: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if zone:
            body["zone"] = zone
        if state:
            body["state"] = state
        if store_id:
            body["store_id"] = store_id
        elif clear_store:
            body["store_id"] = None
        if user_email:
            body["user_email"] = user_email
        if source:
            body["source"] = source
        return await self._request("POST", "/api/v1/presence", json=body)

    # ---- live updates ----

    @property
    def ws_url(self) -> URL:
        url = URL(self.base_url)
        scheme = "wss" if url.scheme == "https" else "ws"
        return url.with_scheme(scheme).joinpath("ws").with_query(token=self._token)

    async def ws_connect(self, heartbeat: float | None = 30.0) -> aiohttp.ClientWebSocketResponse:
        """Open the live-update WebSocket. Caller owns (and must close) the socket."""
        try:
            return await self._session.ws_connect(
                self.ws_url, heartbeat=heartbeat, timeout=aiohttp.ClientWSTimeout(ws_close=10)
            )
        except aiohttp.WSServerHandshakeError as err:
            if err.status == 401:
                raise TodoAppAuthError("websocket rejected token", 401) from err
            raise TodoAppConnectionError(f"websocket handshake failed: {err}") from err
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise TodoAppConnectionError(f"websocket connect failed: {err}") from err
