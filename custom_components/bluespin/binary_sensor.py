"""Binary sensors for a BlueSpin ROC source Pi."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import BlueSpinCoordinator
from .entity import BlueSpinEntity


def _fault(data: dict[str, Any]) -> bool:
    """True when audio is (meant to be) flowing but the ROC path is broken."""
    if data.get("roc_last_error"):
        return True
    streaming = bool(data.get("bt_streaming"))
    if streaming and not data.get("roc_linked"):
        return True
    return streaming and not data.get("roc_receiver_synced")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: BlueSpinCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            BlueSpinBinarySensor(
                coordinator, "pairing_active", lambda d: bool(d.get("bt_pairing_open")),
                icon="mdi:bluetooth-connect",
                attributes=lambda d: {"remaining_s": d.get("bt_pairing_remaining_s", 0)},
            ),
            BlueSpinBinarySensor(
                coordinator, "connected", lambda d: bool(d.get("bt_connected")),
                device_class=BinarySensorDeviceClass.CONNECTIVITY,
                attributes=lambda d: {
                    "device_name": d.get("bt_device_name"),
                    "device_mac": d.get("bt_device_mac"),
                },
            ),
            BlueSpinBinarySensor(
                coordinator, "streaming", lambda d: bool(d.get("bt_streaming")),
                device_class=BinarySensorDeviceClass.SOUND,
                attributes=lambda d: {"codec": d.get("bt_codec")},
            ),
            BlueSpinBinarySensor(
                coordinator, "fault", _fault,
                device_class=BinarySensorDeviceClass.PROBLEM,
                attributes=lambda d: {"error": d.get("roc_last_error") or ""},
            ),
        ]
    )


class BlueSpinBinarySensor(BlueSpinEntity, BinarySensorEntity):
    """Binary sensor derived from the coordinator payload."""

    def __init__(
        self,
        coordinator: BlueSpinCoordinator,
        key: str,
        is_on_fn: Callable[[dict[str, Any]], bool],
        *,
        device_class: BinarySensorDeviceClass | None = None,
        icon: str | None = None,
        attributes: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(coordinator, key)
        self._is_on_fn = is_on_fn
        self._attributes_fn = attributes
        if device_class is not None:
            self._attr_device_class = device_class
        if icon is not None:
            self._attr_icon = icon

    @property
    def is_on(self) -> bool:
        return self._is_on_fn(self.coordinator.data or {})

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self._attributes_fn is None:
            return None
        return self._attributes_fn(self.coordinator.data or {})
