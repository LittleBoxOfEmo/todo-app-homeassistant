"""Config flow for Todo App."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol
from yarl import URL

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_API_TOKEN, CONF_URL
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    TodoAppAuthError,
    TodoAppClient,
    TodoAppConnectionError,
    TodoAppError,
    normalize_url,
)
from .const import (
    CONF_NOTIFY,
    CONF_OPEN_PATH,
    CONF_SNOOZE_MINUTES,
    DEFAULT_SNOOZE_MINUTES,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

TOKEN_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_URL): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
        vol.Required(CONF_API_TOKEN): TOKEN_SELECTOR,
    }
)
REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_API_TOKEN): TOKEN_SELECTOR})


class TodoAppConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Todo App."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> TodoAppOptionsFlow:
        return TodoAppOptionsFlow()

    async def _validate(self, url: str, token: str) -> tuple[dict[str, Any] | None, str | None]:
        """Return (user, error_key)."""
        client = TodoAppClient(async_get_clientsession(self.hass), url, token)
        try:
            return await client.get_me(), None
        except TodoAppAuthError:
            return None, "invalid_auth"
        except TodoAppConnectionError:
            return None, "cannot_connect"
        except TodoAppError:
            return None, "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error validating Todo App credentials")
            return None, "unknown"

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            url = normalize_url(user_input[CONF_URL])
            token = user_input[CONF_API_TOKEN].strip()
            if URL(url).scheme not in ("http", "https") or not URL(url).host:
                errors[CONF_URL] = "invalid_url"
            else:
                user, error = await self._validate(url, token)
                if error:
                    errors["base"] = error
                else:
                    assert user is not None
                    await self.async_set_unique_id(user["id"])
                    self._abort_if_unique_id_configured(updates={CONF_URL: url, CONF_API_TOKEN: token})
                    return self.async_create_entry(
                        title=f"{user['name']} ({URL(url).host})",
                        data={CONF_URL: url, CONF_API_TOKEN: token},
                    )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            token = user_input[CONF_API_TOKEN].strip()
            user, error = await self._validate(entry.data[CONF_URL], token)
            if error:
                errors["base"] = error
            else:
                assert user is not None
                await self.async_set_unique_id(user["id"])
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_API_TOKEN: token}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            errors=errors,
            description_placeholders={"url": entry.data[CONF_URL]},
        )


class TodoAppOptionsFlow(OptionsFlowWithReload):
    """Choose the phones that get this account's reminders."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            user_input[CONF_SNOOZE_MINUTES] = int(user_input[CONF_SNOOZE_MINUTES])
            return self.async_create_entry(data=user_input)

        chosen = self.config_entry.options.get(CONF_NOTIFY, [])
        phones = {
            name
            for name in self.hass.services.async_services_for_domain("notify")
            if name.startswith("mobile_app_")
        }
        schema = vol.Schema(
            {
                vol.Optional(CONF_NOTIFY, default=[]): SelectSelector(
                    SelectSelectorConfig(
                        # Keep a chosen phone that is not loaded right now.
                        options=[
                            {
                                "value": name,
                                "label": name.removeprefix("mobile_app_").replace("_", " ").title(),
                            }
                            for name in sorted(phones | set(chosen))
                        ],
                        multiple=True,
                    )
                ),
                vol.Required(
                    CONF_SNOOZE_MINUTES, default=DEFAULT_SNOOZE_MINUTES
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=5, max=1440, step=5, unit_of_measurement="min", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(CONF_OPEN_PATH): TextSelector(),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, self.config_entry.options),
        )
