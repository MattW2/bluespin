"""Buttons (pairing, reconnect, disconnect, forget) for a BlueSpin source Pi."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import BlueSpinApi, BlueSpinError
from .const import DOMAIN
from .coordinator import BlueSpinCoordinator
from .entity import BlueSpinEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: BlueSpinCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            BlueSpinButton(
                coordinator, "start_pairing",
                lambda api: api.async_start_pairing(),
                icon="mdi:bluetooth-connect",
            ),
            BlueSpinButton(
                coordinator, "stop_pairing",
                lambda api: api.async_stop_pairing(),
                icon="mdi:bluetooth-off",
            ),
            BlueSpinButton(
                coordinator, "reconnect",
                lambda api: api.async_reconnect(),
                icon="mdi:bluetooth-transfer",
            ),
            BlueSpinButton(
                coordinator, "disconnect",
                lambda api: api.async_disconnect(),
                icon="mdi:lan-disconnect",
            ),
            BlueSpinButton(
                coordinator, "forget_all",
                lambda api: api.async_forget_all(),
                icon="mdi:delete-sweep",
            ),
        ]
    )


class BlueSpinButton(BlueSpinEntity, ButtonEntity):
    """A button that calls one API endpoint."""

    def __init__(
        self,
        coordinator: BlueSpinCoordinator,
        key: str,
        action: Callable[[BlueSpinApi], Any],
        *,
        icon: str | None = None,
    ) -> None:
        super().__init__(coordinator, key)
        self._action = action
        if icon is not None:
            self._attr_icon = icon

    async def async_press(self) -> None:
        try:
            await self._action(self.coordinator.api)
        except BlueSpinError as err:
            raise HomeAssistantError(str(err)) from err
        await self.coordinator.async_request_refresh()
