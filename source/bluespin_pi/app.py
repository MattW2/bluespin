"""Main application orchestrator for BlueSpin ROC Source Pi."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket

from .bluetooth_manager import BluetoothManager
from .config import (
    LATENCY_PRESETS,
    VALID_FEC_MODES,
    ZONE_PRESETS,
    AppStatus,
    BlueSpinConfig,
    detect_local_ip,
)
from .level_monitor import LevelMonitorService
from .network import collect_link_info
from .roc_transport import RocTransportManager
from .web_ui import WebUI

logger = logging.getLogger(__name__)


class BlueSpinApp:
    """Coordinates BlueZ A2DP Sink, PipeWire ROC Sink, level monitor, and Web UI."""

    def __init__(self, config: BlueSpinConfig) -> None:
        self.config = config
        self.status = AppStatus(
            friendly_name=config.friendly_name,
            ip_address=detect_local_ip(config.receiver_host),
            device_id=config.ensure_device_id(),
            hostname=socket.gethostname(),
            zone_options=sorted(ZONE_PRESETS),
            latency_options=list(LATENCY_PRESETS),
            fec_options=list(VALID_FEC_MODES),
        )
        self.roc = RocTransportManager(config, self.status)
        self.bt = BluetoothManager(
            config, self.status, on_streaming_changed=self._on_streaming_changed
        )
        self.level_monitor = LevelMonitorService(config, self.status)
        self.web = WebUI(config, self.status, self.bt, self.roc)
        self._ip_task: asyncio.Task[None] | None = None
        self._running = False

    async def start(self) -> None:
        self._running = True
        await self.roc.start()
        self._update_link_info()
        await self.bt.start()
        await self.level_monitor.start()
        await self.web.start()
        self._ip_task = asyncio.create_task(self._refresh_ip_loop(), name="ip-refresh")
        logger.info(
            "BlueSpin ROC is running (%s -> %s:%d [%s])",
            self.status.friendly_name,
            self.status.roc_receiver_host,
            self.status.roc_source_port,
            self.status.roc_target_zone_label,
        )

    async def stop(self) -> None:
        self._running = False
        if self._ip_task is not None:
            self._ip_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._ip_task
            self._ip_task = None
        await self.web.stop()
        await self.level_monitor.stop()
        await self.bt.stop()
        await self.roc.stop()
        logger.info("BlueSpin ROC stopped")

    def _update_link_info(self) -> None:
        """Refresh SSID/band/signal (Wi-Fi) or link speed (Ethernet) for the UI."""
        info = collect_link_info(self.status.net_interface, self.status.net_is_wifi)
        self.status.net_ssid = info.ssid
        self.status.net_band = info.band
        self.status.net_channel = info.channel
        self.status.net_signal_dbm = info.signal_dbm
        self.status.net_signal_pct = info.signal_pct
        self.status.net_link_mbps = info.link_mbps
        self.status.net_speed_mbps = info.speed_mbps

    async def _refresh_ip_loop(self) -> None:
        last_iface = self.status.net_interface
        ticks = 0
        while self._running:
            try:
                self.status.ip_address = detect_local_ip(self.config.receiver_host)
                self.roc.refresh_network_state()
                self._update_link_info()
                if self.status.net_interface != last_iface and (
                    self.config.latency_preset == "auto" or self.config.fec_mode == "auto"
                ):
                    logger.info(
                        "Uplink changed from %s to %s (%s); re-applying ROC tuning",
                        last_iface,
                        self.status.net_interface,
                        "Wi-Fi" if self.status.net_is_wifi else "wired",
                    )
                    await self.roc.apply_and_reload(sync_receiver=True)
                last_iface = self.status.net_interface

                # Every ~60 s, re-post the ROC settings. Identical settings are a
                # no-op on the receiver, but if it rebooted (or the network
                # dropped), this detects the recovery and rebuilds the session.
                ticks += 1
                if ticks % 4 == 0:
                    await self.roc.periodic_sync()
            except Exception:
                logger.debug("Network refresh failed", exc_info=True)
            await asyncio.sleep(15.0)

    async def _on_streaming_changed(self, streaming: bool) -> None:
        """Log A2DP stream transitions; the level monitor follows status.bt_streaming."""
        logger.info(
            "Bluetooth stream %s (device=%s, target=%s)",
            "started" if streaming else "stopped",
            self.status.bt_device_name,
            self.status.roc_target_zone_label,
        )
        if not streaming:
            self.status.audio_level_pct = 0.0
