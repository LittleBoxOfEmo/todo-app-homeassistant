"""The API client."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.todo_app.api import TodoAppClient, TodoAppNotFoundError


async def test_older_server(monkeypatch: pytest.MonkeyPatch) -> None:
    async def request(_self: Any, _method: str, path: str, **_k: Any) -> Any:
        if path == "/api/v1/home-assistant":
            raise TodoAppNotFoundError("no", 404)
        return ["hidden"]

    client = TodoAppClient(None, "http://x", "t")  # type: ignore[arg-type]
    monkeypatch.setattr(TodoAppClient, "_request", request)
    assert await client.get_home_assistant(3) == {"hidden_reminders": ["hidden"]}
