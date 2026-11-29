"""Tests for the BlueSpin Home Assistant integration's HTTP client.

The integration modules import Home Assistant, which is not installed in this
repo's dev venv, so ``api.py`` (HA-free by design) is loaded straight from its
path instead of through the package.
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

API_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "bluespin"
    / "api.py"
)


def load_api_module():
    spec = importlib.util.spec_from_file_location("bluespin_api_under_test", API_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


api_mod = load_api_module()


class Recorder:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, object]] = []


async def _run(handler_factory, body):
    """Start a local API stand-in, run ``body(api)`` and always clean up."""
    recorder = Recorder()

    async def handler(request: web.Request) -> web.StreamResponse:
        payload = None
        if request.can_read_body:
            payload = await request.json()
        recorder.requests.append((request.method, request.path, payload))

        if request.path == "/api/status":
            return web.json_response(
                {
                    "device_id": "abc123",
                    "friendly_name": "BlueSpin Test",
                    "bt_streaming": True,
                    "zone_options": ["kitchen", "deck"],
                }
            )
        if request.path == "/api/notjson":
            return web.Response(text="<html>nope</html>", content_type="text/html")
        if request.path == "/api/broken":
            return web.json_response({"ok": False}, status=500)
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)

    server = TestServer(app)
    await server.start_server()
    session = aiohttp.ClientSession()
    api = api_mod.BlueSpinApi(session, "127.0.0.1", server.port)
    try:
        await body(api, recorder)
    finally:
        await session.close()
        await server.close()


def test_status_is_parsed() -> None:
    async def body(api, recorder):
        status = await api.async_get_status()
        assert status["device_id"] == "abc123"
        assert status["zone_options"] == ["kitchen", "deck"]
        assert recorder.requests == [("GET", "/api/status", None)]

    asyncio.run(_run(None, body))


def test_http_error_becomes_invalid_response() -> None:
    async def body(api, _recorder):
        with pytest.raises(api_mod.InvalidResponse):
            await api.async_post("/api/broken")

    asyncio.run(_run(None, body))


def test_non_json_becomes_invalid_response() -> None:
    async def body(api, _recorder):
        with pytest.raises(api_mod.InvalidResponse):
            await api._request("GET", "/api/notjson")

    asyncio.run(_run(None, body))


def test_unreachable_host_becomes_cannot_connect() -> None:
    async def body(_api, _recorder):
        session = aiohttp.ClientSession()
        try:
            # Port 1 is never served; fail fast instead of waiting for a timeout.
            dead = api_mod.BlueSpinApi(session, "127.0.0.1", 1)
            with pytest.raises(api_mod.CannotConnect):
                await dead.async_get_status()
        finally:
            await session.close()

    asyncio.run(_run(None, body))


def test_write_helpers_send_the_expected_payloads() -> None:
    async def body(api, recorder):
        await api.async_start_pairing()          # no duration -> empty object
        await api.async_start_pairing(45)
        await api.async_stop_pairing()
        await api.async_reconnect()
        await api.async_disconnect()
        await api.async_forget_all()
        await api.async_set_allow_connect(False)
        await api.async_set_zone("deck")
        await api.async_set_latency_preset("low")
        await api.async_set_fec_mode("rs8m")

        sent = [(method, path, payload) for method, path, payload in recorder.requests]
        assert sent == [
            ("POST", "/api/bt/pair/start", {}),
            ("POST", "/api/bt/pair/start", {"duration_s": 45}),
            ("POST", "/api/bt/pair/stop", {}),
            ("POST", "/api/bt/reconnect", {}),
            ("POST", "/api/bt/disconnect", {}),
            ("POST", "/api/bt/forget", {}),
            ("POST", "/api/bt/allow_connect", {"enabled": False}),
            ("POST", "/api/roc/settings", {"target_zone": "deck"}),
            ("POST", "/api/roc/settings", {"latency_preset": "low"}),
            ("POST", "/api/roc/settings", {"fec_mode": "rs8m"}),
        ]

    asyncio.run(_run(None, body))
