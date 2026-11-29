"""Selects (zone, latency preset, FEC) for a BlueSpin ROC source Pi."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.select import SelectEntity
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
            BlueSpinSelect(
                coordinator,
                "output_zone",
                lambda d: d.get("zone_options") or ["kitchen", "deck"],
                lambda d: d.get("roc_target_zone"),
                lambda api, option: api.async_set_zone(option),
                icon="mdi:speaker-multiple",
            ),
            BlueSpinSelect(
                coordinator,
                "latency_preset",
                lambda d: d.get("latency_options") or ["auto", "low", "balanced", "wifi"],
                lambda d: d.get("roc_latency_preset"),
                lambda api, option: api.async_set_latency_preset(option),
                icon="mdi:timer-cog-outline",
            ),
            BlueSpinSelect(
                coordinator,
                "fec_mode",
                lambda d: d.get("fec_options") or ["auto", "disable", "rs8m"],
                lambda d: d.get("roc_fec_mode"),
                lambda api, option: api.async_set_fec_mode(option),
                icon="mdi:shield-check-outline",
            ),
        ]
    )


class BlueSpinSelect(BlueSpinEntity, SelectEntity):
    """Select backed by one /api/roc/settings field."""

    def __init__(
        self,
        coordinator: BlueSpinCoordinator,
        key: str,
        options_fn: Callable[[dict[str, Any]], list[str]],
        current_fn: Callable[[dict[str, Any]], str | None],
        setter: Callable[[BlueSpinApi, str], Any],
        *,
        icon: str | None = None,
    ) -> None:
        super().__init__(coordinator, key)
        self._options_fn = options_fn
        self._current_fn = current_fn
        self._setter = setter
        if icon is not None:
            self._attr_icon = icon

    @property
    def options(self) -> list[str]:
        return [str(option) for option in self._options_fn(self.coordinator.data or {})]

    @property
    def current_option(self) -> str | None:
        value = self._current_fn(self.coordinator.data or {})
        return value if value in self.options else None

    async def async_select_option(self, option: str) -> None:
        try:
            await self._setter(self.coordinator.api, option)
        except BlueSpinError as err:
            raise HomeAssistantError(str(err)) from err
        await self.coordinator.async_request_refresh()
