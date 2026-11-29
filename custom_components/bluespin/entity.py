"""Shared entity base for BlueSpin ROC."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, MODEL
from .coordinator import BlueSpinCoordinator


class BlueSpinEntity(CoordinatorEntity[BlueSpinCoordinator]):
    """An entity backed by one source Pi's coordinator."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: BlueSpinCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_translation_key = key
        identity = coordinator.entry.unique_id or coordinator.entry.entry_id
        self._attr_unique_id = f"{identity}_{key}"

    @property
    def device_info(self) -> DeviceInfo:
        data = self.coordinator.data or {}
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.entry.unique_id or self.coordinator.entry.entry_id)},
            name=data.get("friendly_name") or self.coordinator.entry.title,
            manufacturer=data.get("manufacturer") or MANUFACTURER,
            model=data.get("model") or MODEL,
            sw_version=data.get("version"),
            configuration_url=self.coordinator.api.base_url,
        )

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None
