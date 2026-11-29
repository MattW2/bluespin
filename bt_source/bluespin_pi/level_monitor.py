"""Lightweight audio level monitor for the Web UI (active only while streaming)."""

from __future__ import annotations

import asyncio
import logging
import shutil

import numpy as np

from .config import AppStatus, BlueSpinConfig
from .roc_transport import ROC_SINK_NAME

logger = logging.getLogger(__name__)


def compute_rms_percent(pcm_s16le: bytes) -> float:
    """Return normalized RMS audio level (0.0 .. 100.0) from interleaved s16le PCM."""
    if not pcm_s16le:
        return 0.0
    samples = np.frombuffer(pcm_s16le, dtype=np.int16)
    if samples.size == 0:
        return 0.0
    rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2)))
    return min(100.0, (rms / 32768.0) * 100.0 * 2.5)


class LevelMonitorService:
    """Samples the ROC sink monitor via pw-record only while Bluetooth is streaming."""

    def __init__(self, config: BlueSpinConfig, status: AppStatus) -> None:
        self._config = config
        self._status = status
        self._chunk_bytes = (config.sample_rate * 50 // 1000) * config.channels * 2  # 50 ms
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._running = False

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._monitor_loop(), name="roc-level-monitor")

    async def stop(self) -> None:
        self._running = False
        if self._proc is not None and self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except TimeoutError:
                self._proc.kill()
        if self._task is not None:
            self._task.cancel()
            self._task = None
        self._status.audio_level_pct = 0.0

    async def _monitor_loop(self) -> None:
        backoff_s = 0.5
        while self._running:
            if not self._status.bt_streaming or not self._status.roc_sink_ready:
                self._status.audio_level_pct = 0.0
                backoff_s = 0.5
                await asyncio.sleep(0.5)
                continue

            if not shutil.which("pw-record"):
                await asyncio.sleep(2.0)
                continue

            cmd = [
                "pw-record",
                "--raw",
                "--rate",
                str(self._config.sample_rate),
                "--channels",
                str(self._config.channels),
                "--format",
                "s16",
                "--target",
                ROC_SINK_NAME,
                "-",
            ]
            chunks_read = 0
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                assert self._proc.stdout is not None
                while self._running and self._status.bt_streaming and self._proc.returncode is None:
                    data = await self._proc.stdout.readexactly(self._chunk_bytes)
                    chunks_read += 1
                    if chunks_read >= 5:
                        backoff_s = 0.5
                    self._status.audio_level_pct = round(compute_rms_percent(data), 1)
            except asyncio.IncompleteReadError:
                logger.debug("Level monitor EOF; backing off %.1fs", backoff_s)
                await asyncio.sleep(backoff_s)
                backoff_s = min(5.0, backoff_s * 2.0)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("Level monitor error; backing off %.1fs", backoff_s, exc_info=True)
                await asyncio.sleep(backoff_s)
                backoff_s = min(5.0, backoff_s * 2.0)
            finally:
                if self._proc is not None and self._proc.returncode is None:
                    self._proc.kill()
                self._proc = None
                self._status.audio_level_pct = 0.0
