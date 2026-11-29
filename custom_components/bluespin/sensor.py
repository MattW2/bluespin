"""Sensors for a BlueSpin ROC source Pi."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.sensor import (
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import BlueSpinCoordinator
from .entity import BlueSpinEntity


def _status_text(data: dict[str, Any]) -> str:
    if data.get("bt_streaming"):
        return "Streaming"
    if data.get("bt_connected"):
        return "Connected (idle)"
    if data.get("bt_pairing_open"):
        return f"Pairing ({data.get('bt_pairing_remaining_s', 0)}s)"
    return "Waiting"


def _latency_attributes(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "preset": data.get("roc_latency_preset"),
        "fec_mode": data.get("roc_fec_mode"),
        "fec_code": data.get("roc_fec_code"),
        "source_port": data.get("roc_source_port"),
        "repair_port": data.get("roc_repair_port"),
        "control_port": data.get("roc_control_port"),
        "receiver": data.get("roc_receiver_host"),
    }


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: BlueSpinCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            BlueSpinSensor(coordinator, "status", _status_text),
            BlueSpinSensor(
                coordinator,
                "connected_device",
                lambda d: d.get("bt_device_name") if d.get("bt_connected") else None,
            ),
            BlueSpinSensor(
                coordinator,
                "paired_devices",
                lambda d: d.get("bt_paired_count", 0),
                lambda d: {"devices": d.get("bt_paired_devices") or []},
            ),
            BlueSpinSensor(
                coordinator,
                "audio_level",
                lambda d: d.get("audio_level_pct"),
                unit=PERCENTAGE,
                state_class=SensorStateClass.MEASUREMENT,
                icon="mdi:waveform",
            ),
            BlueSpinSensor(
                coordinator,
                "latency",
                lambda d: d.get("roc_effective_latency_ms"),
                _latency_attributes,
                unit=UnitOfTime.MILLISECONDS,
                state_class=SensorStateClass.MEASUREMENT,
                icon="mdi:timer-outline",
            ),
            BlueSpinSensor(
                coordinator,
                "codec",
                lambda d: d.get("bt_codec") if d.get("bt_connected") else None,
                icon="mdi:bluetooth-audio",
            ),
            BlueSpinSensor(
                coordinator,
                "target_zone",
                lambda d: d.get("roc_target_zone_label"),
                icon="mdi:speaker-multiple",
            ),
            BlueSpinSensor(
                coordinator,
                "ip_address",
                lambda d: d.get("ip_address"),
                entity_category=EntityCategory.DIAGNOSTIC,
                icon="mdi:ip-network",
            ),
            BlueSpinSensor(
                coordinator,
                "version",
                lambda d: d.get("version"),
                entity_category=EntityCategory.DIAGNOSTIC,
                icon="mdi:information-outline",
            ),
        ]
    )


class BlueSpinSensor(BlueSpinEntity, SensorEntity):
    """A sensor whose value is derived from the coordinator payload."""

    def __init__(
        self,
        coordinator: BlueSpinCoordinator,
        key: str,
        value_fn: Callable[[dict[str, Any]], Any],
        attrs_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        *,
        unit: str | None = None,
        state_class: SensorStateClass | None = None,
        entity_category: EntityCategory | None = None,
        icon: str | None = None,
    ) -> None:
        super().__init__(coordinator, key)
        self._value_fn = value_fn
        self._attrs_fn = attrs_fn
        if unit is not None:
            self._attr_native_unit_of_measurement = unit
        if state_class is not None:
            self._attr_state_class = state_class
        if entity_category is not None:
            self._attr_entity_category = entity_category
        if icon is not None:
            self._attr_icon = icon

    @property
    def native_value(self) -> Any:
        return self._value_fn(self.coordinator.data or {})

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self._attrs_fn is None:
            return None
        return self._attrs_fn(self.coordinator.data or {})
