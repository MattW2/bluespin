"""Async client for the BlueSpin ROC source REST API.

Deliberately free of Home Assistant imports so it can be unit tested on its own.
"""

from __future__ import annotations

from typing import Any

import aiohttp

DEFAULT_PORT = 8080
REQUEST_TIMEOUT = 8.0


class BlueSpinError(Exception):
    """Base error for the BlueSpin API."""


class CannotConnect(BlueSpinError):
    """The Pi did not answer (offline, wrong host, firewall)."""


class InvalidResponse(BlueSpinError):
    """The Pi answered, but not with the JSON we expect."""


class BlueSpinApi:
    """Thin wrapper over ``http://<host>:<port>/api/...``."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int = DEFAULT_PORT,
    ) -> None:
        self._session = session
        self.host = host
        self.port = port

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            async with self._session.request(
                method,
                url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as response:
                if response.status >= 400:
                    body = (await response.text())[:200]
                    raise InvalidResponse(
                        f"{method} {path} -> HTTP {response.status}: {body}"
                    )
                try:
                    data = await response.json(content_type=None)
                except ValueError as err:
                    raise InvalidResponse(f"{url}: body is not JSON") from err
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            raise CannotConnect(f"{url}: {err}") from err

        if not isinstance(data, dict):
            raise InvalidResponse(f"{url}: expected a JSON object")
        return data

    # -- reads ------------------------------------------------------------

    async def async_get_status(self) -> dict[str, Any]:
        """Return the full /api/status payload."""
        return await self._request("GET", "/api/status")

    # -- writes -----------------------------------------------------------

    async def async_post(
        self, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return await self._request("POST", path, payload or {})

    async def async_start_pairing(self, duration_s: int | None = None) -> None:
        payload: dict[str, Any] = {}
        if duration_s is not None:
            payload["duration_s"] = int(duration_s)
        await self.async_post("/api/bt/pair/start", payload)

    async def async_stop_pairing(self) -> None:
        await self.async_post("/api/bt/pair/stop")

    async def async_reconnect(self) -> None:
        await self.async_post("/api/bt/reconnect")

    async def async_disconnect(self) -> None:
        await self.async_post("/api/bt/disconnect")

    async def async_forget_all(self) -> None:
        await self.async_post("/api/bt/forget")

    async def async_set_allow_connect(self, enabled: bool) -> None:
        await self.async_post("/api/bt/allow_connect", {"enabled": bool(enabled)})

    async def async_set_zone(self, zone: str) -> None:
        await self.async_post("/api/roc/settings", {"target_zone": zone})

    async def async_set_latency_preset(self, preset: str) -> None:
        await self.async_post("/api/roc/settings", {"latency_preset": preset})

    async def async_set_fec_mode(self, mode: str) -> None:
        await self.async_post("/api/roc/settings", {"fec_mode": mode})
