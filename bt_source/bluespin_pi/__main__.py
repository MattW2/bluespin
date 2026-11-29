"""Entry point for running BlueSpin Pi as a module (`python -m bluespin_pi`)."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

from .app import BlueSpinApp
from .config import BlueSpinConfig


def main() -> None:
    cfg = BlueSpinConfig.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    app = BlueSpinApp(cfg)

    async def _runner() -> None:
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        if sys.platform != "win32":
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, stop_event.set)

        await app.start()
        try:
            await stop_event.wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            await app.stop()

    try:
        asyncio.run(_runner())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
