"""The BlueSpin ROC integration.

One config entry per source Pi. Entities are grouped by device in the registry,
so several Pis ("BlueSpin Kitchen", "BlueSpin Deck", ...) coexist cleanly.
"""

from __future__ import annotations

import logging
from pathlib import Path

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import BlueSpinApi, BlueSpinError
from .const import (
    DOMAIN,
    PLATFORMS,
    SERVICE_ALLOW_CONNECT,
    SERVICE_DISCONNECT,
    SERVICE_FORGET_ALL,
    SERVICE_RECONNECT,
    SERVICE_SET_FEC,
    SERVICE_SET_LATENCY,
    SERVICE_SET_ZONE,
    SERVICE_START_PAIRING,
    SERVICE_STOP_PAIRING,
)
from .coordinator import BlueSpinCoordinator

_LOGGER = logging.getLogger(__name__)

CARD_URL = "/bluespin/bluespin-card.js"
CARD_REGISTERED = f"{DOMAIN}_card_registered"

# Python 3.12's `type X = ...` alias is avoided so the file also parses on the
# 3.11 dev venv used for lint/tests.
BlueSpinConfigEntry = ConfigEntry


async def async_setup_entry(hass: HomeAssistant, entry: BlueSpinConfigEntry) -> bool:
    api = BlueSpinApi(
        async_get_clientsession(hass),
        entry.data[CONF_HOST],
        entry.data.get(CONF_PORT, 8080),
    )
    coordinator = BlueSpinCoordinator(hass, entry, api)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await _async_register_card(hass)
    _async_register_services(hass)

    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BlueSpinConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unloaded


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def _async_register_card(hass: HomeAssistant) -> None:
    """Serve the optional Lovelace card from the integration directory."""
    if hass.data.get(CARD_REGISTERED):
        return
    try:
        from homeassistant.components.http import StaticPathConfig

        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    CARD_URL,
                    str(Path(__file__).parent / "frontend" / "bluespin-card.js"),
                    True,
                )
            ]
        )
    except Exception:  # noqa: BLE001 - the card is optional, never fail setup
        _LOGGER.warning("Could not register the BlueSpin card", exc_info=True)
        return
    hass.data[CARD_REGISTERED] = True


def _coordinator_for_device(hass: HomeAssistant, device_id: str) -> BlueSpinCoordinator:
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError(f"Unknown device: {device_id}")
    for entry_id in device.config_entries:
        coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
        if coordinator is not None:
            return coordinator
    raise ServiceValidationError(
        "That device is not a BlueSpin source (no loaded config entry)"
    )


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_START_PAIRING):
        return

    base = {vol.Required("device_id"): cv.string}

    def handler(action):
        async def _run(call: ServiceCall) -> None:
            coordinator = _coordinator_for_device(hass, call.data["device_id"])
            try:
                await action(coordinator.api, call.data)
            except BlueSpinError as err:
                raise ServiceValidationError(str(err)) from err
            await coordinator.async_request_refresh()

        return _run

    services = {
        SERVICE_START_PAIRING: (
            handler(lambda api, data: api.async_start_pairing(data.get("duration_s"))),
            vol.Schema(
                {
                    **base,
                    vol.Optional("duration_s"): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=3600)
                    ),
                }
            ),
        ),
        SERVICE_STOP_PAIRING: (
            handler(lambda api, _data: api.async_stop_pairing()),
            vol.Schema(base),
        ),
        SERVICE_RECONNECT: (
            handler(lambda api, _data: api.async_reconnect()),
            vol.Schema(base),
        ),
        SERVICE_DISCONNECT: (
            handler(lambda api, _data: api.async_disconnect()),
            vol.Schema(base),
        ),
        SERVICE_FORGET_ALL: (
            handler(lambda api, _data: api.async_forget_all()),
            vol.Schema(base),
        ),
        SERVICE_SET_ZONE: (
            handler(lambda api, data: api.async_set_zone(data["zone"])),
            vol.Schema({**base, vol.Required("zone"): cv.string}),
        ),
        SERVICE_SET_LATENCY: (
            handler(lambda api, data: api.async_set_latency_preset(data["preset"])),
            vol.Schema({**base, vol.Required("preset"): cv.string}),
        ),
        SERVICE_SET_FEC: (
            handler(lambda api, data: api.async_set_fec_mode(data["mode"])),
            vol.Schema({**base, vol.Required("mode"): cv.string}),
        ),
        SERVICE_ALLOW_CONNECT: (
            handler(lambda api, data: api.async_set_allow_connect(bool(data["enabled"]))),
            vol.Schema({**base, vol.Required("enabled"): cv.boolean}),
        ),
    }

    for name, (callback, schema) in services.items():
        hass.services.async_register(DOMAIN, name, callback, schema=schema)
