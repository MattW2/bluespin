"""Main application orchestrator for BlueSpin ROC Source Pi."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from .bluetooth_manager import BluetoothManager
from .config import AppStatus, BlueSpinConfig, detect_local_ip
from .level_monitor import LevelMonitorService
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
        )
        self.roc = RocTransportManager(config, self.status)
        self.bt = BluetoothManager(config, self.status)
        self.level_monitor = LevelMonitorService(config, self.status)
        self.web = WebUI(config, self.status, self.bt, self.roc)
        self._ip_task: asyncio.Task[None] | None = None
        self._running = False

    async def start(self) -> None:
        self._running = True
        await self.roc.start()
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

    async def _refresh_ip_loop(self) -> None:
        while self._running:
            self.status.ip_address = detect_local_ip(self.config.receiver_host)
            await asyncio.sleep(15.0)
