"""Switch for the "allow new Bluetooth connections" gate."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import BlueSpinError
from .const import DOMAIN
from .coordinator import BlueSpinCoordinator
from .entity import BlueSpinEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: BlueSpinCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([BlueSpinAllowConnectSwitch(coordinator)])


class BlueSpinAllowConnectSwitch(BlueSpinEntity, SwitchEntity):
    """Mirror of the Pi's bt_allow_connect flag."""

    def __init__(self, coordinator: BlueSpinCoordinator) -> None:
        super().__init__(coordinator, "allow_connect")
        self._attr_icon = "mdi:bluetooth-connect"

    @property
    def is_on(self) -> bool:
        return bool((self.coordinator.data or {}).get("bt_allow_connect", True))

    async def async_turn_on(self, **kwargs) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._async_set(False)

    async def _async_set(self, enabled: bool) -> None:
        try:
            await self.coordinator.api.async_set_allow_connect(enabled)
        except BlueSpinError as err:
            raise HomeAssistantError(str(err)) from err
        await self.coordinator.async_request_refresh()
