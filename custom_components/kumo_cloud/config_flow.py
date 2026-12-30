"""Config flow for the Kumo Cloud integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import KumoCloudAPI, KumoCloudAuthError, KumoCloudConnectionError
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_RESEND_UNDONE,
    CONF_SENSORS_ONLY,
    CONF_SITE_ID,
    DOMAIN,
)

if TYPE_CHECKING:
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

_LOGGER = logging.getLogger(__name__)

PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
DATA_SCHEMA_USER = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
        vol.Required(CONF_SENSORS_ONLY, default=False): bool,
    }
)
DATA_SCHEMA_REAUTH = vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR})


async def validate_auth(
    hass: HomeAssistant, user_input: dict[str, Any]
) -> dict[str, Any]:
    """Validate credentials and return account info.

    Only KumoCloudAuthError / KumoCloudConnectionError propagate -- the
    caller maps them to "invalid_auth" / "cannot_connect" errors in the
    config-flow UI. Other exceptions bubble up to the caller's
    `except Exception` branch, which surfaces an "unknown" error.
    """
    api = KumoCloudAPI(hass)

    await api.login(
        user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
    )
    await api.get_account_info()
    sites = await api.get_sites()

    return {
        "sites": sites,
        "api": api,
    }


class KumoCloudConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Kumo Cloud."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self.data: dict[str, Any] = {}
        self.api: KumoCloudAPI | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return KumoOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                info = await validate_auth(self.hass, user_input)

                self.data[CONF_USERNAME] = user_input[CONF_USERNAME]
                if not info["sites"]:
                    return self.async_abort(reason="no_sites")
                configured = self._configured_sites()
                self.data["sites"] = [
                    site for site in info["sites"] if site["id"] not in configured
                ]
                if not self.data["sites"]:
                    return self.async_abort(reason="already_configured")
                self.data[CONF_SENSORS_ONLY] = user_input.get(CONF_SENSORS_ONLY, False)
                self.api = info["api"]

                # If only one site, auto-select it
                if len(info["sites"]) == 1:
                    site = info["sites"][0]
                    self.data[CONF_SITE_ID] = site["id"]
                    return await self._create_entry()

                # Multiple sites, let user choose
                return await self.async_step_site()

            except AbortFlow:
                raise
            except KumoCloudAuthError:
                errors["base"] = "invalid_auth"
            except KumoCloudConnectionError:
                errors["base"] = "cannot_connect"
            except Exception as err:
                # Exception messages and chained errors can include credentials.
                _LOGGER.error("Unexpected sign-in error (%s)", type(err).__name__)
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="user",
            data_schema=DATA_SCHEMA_USER,
            errors=errors,
        )

    async def async_step_site(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle site selection step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self.data[CONF_SITE_ID] = user_input[CONF_SITE_ID]
            return await self._create_entry()

        # Create site selection schema
        sites = self.data["sites"]
        site_options = {site["id"]: site["name"] for site in sites}

        data_schema = vol.Schema({vol.Required(CONF_SITE_ID): vol.In(site_options)})

        return self.async_show_form(
            step_id="site",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={"num_sites": str(len(sites))},
        )

    def _configured_sites(self) -> set[str]:
        """Also recognize entries created with the old username unique ID."""
        return {entry.data[CONF_SITE_ID] for entry in self._async_current_entries()}

    async def _create_entry(self) -> ConfigFlowResult:
        """Create the config entry."""
        # Find the selected site
        selected_site = next(
            site for site in self.data["sites"] if site["id"] == self.data[CONF_SITE_ID]
        )

        site_id = self.data[CONF_SITE_ID]
        if site_id in self._configured_sites():
            return self.async_abort(reason="already_configured")
        await self.async_set_unique_id(f"site:{site_id}")
        self._abort_if_unique_id_configured()

        return self.async_create_entry(
            title=f"Kumo Cloud - {selected_site['name']}",
            options={CONF_SENSORS_ONLY: self.data[CONF_SENSORS_ONLY]},
            data={
                CONF_USERNAME: self.data[CONF_USERNAME],
                CONF_SITE_ID: self.data[CONF_SITE_ID],
                CONF_ACCESS_TOKEN: self.api.access_token,
                CONF_REFRESH_TOKEN: self.api.refresh_token,
            },
        )

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """DHCP cannot identify a site. Add further sites manually."""
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        return await self.async_step_user()

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle reauth flow."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reauth confirmation."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                # Get the original entry data
                entry = self._get_reauth_entry()
                username = entry.data[CONF_USERNAME]

                # Validate new password
                info = await validate_auth(
                    self.hass,
                    {CONF_USERNAME: username, CONF_PASSWORD: user_input[CONF_PASSWORD]},
                )

                if not any(site["id"] == entry.data[CONF_SITE_ID] for site in info["sites"]):
                    return self.async_show_form(
                        step_id="reauth_confirm",
                        data_schema=DATA_SCHEMA_REAUTH,
                        errors={"base": "site_missing"},
                    )
                # Update the entry with new tokens
                return self.async_update_reload_and_abort(
                    entry,
                    data={
                        **{k: v for k, v in entry.data.items() if k != CONF_PASSWORD},
                        CONF_ACCESS_TOKEN: info["api"].access_token,
                        CONF_REFRESH_TOKEN: info["api"].refresh_token,
                    },
                )

            except KumoCloudAuthError:
                errors["base"] = "invalid_auth"
            except KumoCloudConnectionError:
                errors["base"] = "cannot_connect"
            except Exception as err:
                _LOGGER.error(
                    "Unexpected reauthentication error (%s)", type(err).__name__
                )
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=DATA_SCHEMA_REAUTH,
            errors=errors,
        )


class KumoOptionsFlow(OptionsFlow):
    """Reload only for sensors only, never for token updates. Resends apply live."""

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(title="", data={**options, **user_input})
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_SENSORS_ONLY, default=options.get(CONF_SENSORS_ONLY, False)
                ): bool,
                vol.Required(
                    CONF_RESEND_UNDONE, default=options.get(CONF_RESEND_UNDONE, False)
                ): bool,
            }),
        )
