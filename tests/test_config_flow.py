"""Config flow tests (server mocked)."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.const import CONF_API_TOKEN, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.todo_app.api import TodoAppAuthError, TodoAppConnectionError
from custom_components.todo_app.const import DOMAIN

ME = {"id": "user-1", "name": "Alex", "email": "r@example.com", "admin": True}
GET_ME = "custom_components.todo_app.config_flow.TodoAppClient.get_me"
SETUP = "custom_components.todo_app.async_setup_entry"


async def test_user_flow_creates_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    with patch(GET_ME, return_value=ME), patch(SETUP, return_value=True) as setup:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_URL: " http://todo.local:8790/ ", CONF_API_TOKEN: " tda_abc "},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Alex (todo.local)"
    assert result["data"] == {CONF_URL: "http://todo.local:8790", CONF_API_TOKEN: "tda_abc"}
    assert result["result"].unique_id == "user-1"
    assert len(setup.mock_calls) == 1


async def test_user_flow_errors(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(GET_ME, side_effect=TodoAppAuthError("nope", 401)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_URL: "http://todo.local", CONF_API_TOKEN: "bad"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}

    with patch(GET_ME, side_effect=TodoAppConnectionError("down")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_URL: "http://todo.local", CONF_API_TOKEN: "x"}
        )
    assert result["errors"] == {"base": "cannot_connect"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: "todo.local", CONF_API_TOKEN: "x"}
    )
    assert result["errors"] == {CONF_URL: "invalid_url"}

    # Recovers after fixing the input.
    with patch(GET_ME, return_value=ME), patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_URL: "http://todo.local", CONF_API_TOKEN: "tda_ok"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_already_configured(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-1",
        data={CONF_URL: "http://old", CONF_API_TOKEN: "tda_old"},
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(GET_ME, return_value=ME), patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_URL: "http://new", CONF_API_TOKEN: "tda_new"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.data[CONF_URL] == "http://new"
