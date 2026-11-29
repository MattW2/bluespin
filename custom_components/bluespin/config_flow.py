"""Config flow for the BlueSpin ROC integration (manual + mDNS discovery)."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import zeroconf
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import BlueSpinApi, CannotConnect, InvalidResponse
from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


async def async_probe(hass, host: str, port: int) -> dict[str, Any]:
    """Fetch /api/status once, raising a typed error on failure."""
    api = BlueSpinApi(async_get_clientsession(hass), host, port)
    return await api.async_get_status()


class BlueSpinConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add one BlueSpin source Pi."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered: dict[str, Any] | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            try:
                status = await async_probe(self.hass, host, port)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidResponse:
                errors["base"] = "invalid_response"
            else:
                await self.async_set_unique_id(
                    status.get("device_id") or f"{host}:{port}"
                )
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: host, CONF_PORT: port}
                )
                return self.async_create_entry(
                    title=status.get("friendly_name") or f"BlueSpin {host}",
                    data={CONF_HOST: host, CONF_PORT: port},
                    options={CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL},
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): str,
                    vol.Optional(CONF_PORT, default=DEFAULT_PORT): int,
                }
            ),
            errors=errors,
        )

    async def async_step_zeroconf(
        self, discovery_info: zeroconf.ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        properties = discovery_info.properties or {}
        device_id = properties.get("id")
        if not device_id:
            return self.async_abort(reason="missing_device_id")

        host = discovery_info.host
        port = discovery_info.port or DEFAULT_PORT
        await self.async_set_unique_id(device_id)
        self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})

        self._discovered = {
            CONF_HOST: host,
            CONF_PORT: port,
            "name": properties.get("name") or f"BlueSpin {host}",
            "zone": properties.get("zone"),
        }
        self.context["title_placeholders"] = {"name": self._discovered["name"]}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._discovered is None:
            return self.async_abort(reason="missing_device_id")

        host = self._discovered[CONF_HOST]
        port = self._discovered[CONF_PORT]

        if user_input is not None:
            try:
                status = await async_probe(self.hass, host, port)
            except (CannotConnect, InvalidResponse):
                return self.async_abort(reason="cannot_connect")
            return self.async_create_entry(
                title=status.get("friendly_name") or self._discovered["name"],
                data={CONF_HOST: host, CONF_PORT: port},
                options={CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL},
            )

        return self.async_show_form(
            step_id="zeroconf_confirm",
            description_placeholders={
                "name": self._discovered["name"],
                "host": host,
            },
        )

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> BlueSpinOptionsFlow:
        return BlueSpinOptionsFlow(config_entry)


class BlueSpinOptionsFlow(OptionsFlow):
    """Polling interval for one Pi."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current = self._entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_SCAN_INTERVAL, default=current): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL),
                    )
                }
            ),
        )
