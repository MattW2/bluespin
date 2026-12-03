"""Lightweight aiohttp web dashboard & Home Assistant REST API for BlueSpin ROC."""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import shutil
from dataclasses import asdict
from importlib import resources

from aiohttp import web

from . import __version__
from .bluetooth_manager import BluetoothManager
from .config import LATENCY_PRESETS, VALID_FEC_MODES, ZONE_PRESETS, AppStatus, BlueSpinConfig
from .roc_transport import RocTransportManager

logger = logging.getLogger(__name__)

_TEMPLATE_FILE = "templates/dashboard.html"


def _load_template() -> str:
    """Read the dashboard HTML from the package's templates directory."""
    path = resources.files(__package__).joinpath(_TEMPLATE_FILE)
    return path.read_text(encoding="utf-8")


def _as_int(value: object) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _valid_port(value: object) -> int | None:
    port = _as_int(value)
    if port is None or not 1 <= port <= 65535:
        return None
    return port


def _bad_request(message: str) -> web.HTTPBadRequest:
    """400 with a machine-readable error the dashboard can toast."""
    return web.HTTPBadRequest(
        text=json.dumps({"ok": False, "error": message}),
        content_type="application/json",
    )


class WebUI:
    """HTTP dashboard & REST API for controlling BlueSpin ROC and Home Assistant integration."""

    def __init__(
        self,
        config: BlueSpinConfig,
        status: AppStatus,
        bt: BluetoothManager,
        roc: RocTransportManager,
    ) -> None:
        self._config = config
        self._status = status
        self._bt = bt
        self._roc = roc
        self._runner: web.AppRunner | None = None
        self.bound_port: int = config.web_port
        try:
            self._template = _load_template()
        except OSError:
            logger.exception("Dashboard template %s is missing", _TEMPLATE_FILE)
            self._template = "<h1>Dashboard template missing</h1>"

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_get("/api/logs", self._handle_logs)
        app.router.add_post("/api/bt/pair/start", self._handle_pair_start)
        app.router.add_post("/api/bt/pair/stop", self._handle_pair_stop)
        app.router.add_post("/api/bt/disconnect", self._handle_disconnect)
        app.router.add_post("/api/bt/reconnect", self._handle_reconnect)
        app.router.add_post("/api/bt/forget", self._handle_forget)
        app.router.add_post("/api/bt/allow_connect", self._handle_allow_connect)
        app.router.add_post("/api/roc/settings", self._handle_roc_settings)
        app.router.add_post("/api/roc/restart", self._handle_roc_restart)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "0.0.0.0", self._config.web_port)
        await site.start()
        if self._runner.addresses:
            self.bound_port = int(self._runner.addresses[0][1])
        logger.info("Web dashboard listening on http://0.0.0.0:%d/", self.bound_port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _json_body(self, request: web.Request) -> dict:
        """Parse an optional JSON object body; 400 on malformed input."""
        if not request.can_read_body:
            return {}
        raw = await request.text()
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise _bad_request(f"Invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise _bad_request("Body must be a JSON object")
        return data

    async def _handle_index(self, _request: web.Request) -> web.Response:
        page = (
            self._template.replace("__TITLE__", html.escape(self._status.friendly_name))
            .replace("__VERSION__", html.escape(__version__))
        )
        return web.Response(text=page, content_type="text/html")

    async def _handle_status(self, _request: web.Request) -> web.Response:
        payload = asdict(self._status)
        payload["version"] = __version__
        return web.json_response(payload)

    async def _handle_logs(self, request: web.Request) -> web.Response:
        lines = _as_int(request.query.get("lines", "100")) or 100
        lines = max(1, min(500, lines))
        if not shutil.which("journalctl"):
            return web.json_response(
                {"ok": False, "lines": [], "error": "journalctl is not available on this host"}
            )
        cmd = ["journalctl", "-u", "bluespin", "-n", str(lines), "--no-pager", "-o", "short-iso"]
        # Must not block the event loop: this coroutine shares it with the Bluetooth
        # D-Bus poller and every /api/status request.
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=8)
        except TimeoutError:
            proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            return web.json_response(
                {"ok": False, "lines": [], "error": "journalctl timed out after 8 s"}
            )
        out = raw_out.decode("utf-8", "replace").splitlines()
        err = raw_err.decode("utf-8", "replace").strip()
        if proc.returncode and not out:
            return web.json_response({
                "ok": False,
                "lines": [],
                "error": f"journalctl exit {proc.returncode}: {err}",
            })
        return web.json_response({"ok": True, "lines": out, "service": "bluespin"})

    async def _handle_pair_start(self, request: web.Request) -> web.Response:
        data = await self._json_body(request)
        duration_s: float | None = None
        if data.get("duration_s") is not None:
            try:
                duration_s = float(data["duration_s"])
            except (TypeError, ValueError) as exc:
                raise _bad_request("duration_s must be a number") from exc
            if not 1 <= duration_s <= 3600:
                raise _bad_request("duration_s must be between 1 and 3600 seconds")
        await self._bt.start_pairing(duration_s=duration_s)
        return web.json_response({
            "ok": True,
            "bt_pairing_open": True,
            "status": asdict(self._status),
        })

    async def _handle_pair_stop(self, _request: web.Request) -> web.Response:
        await self._bt.stop_pairing()
        return web.json_response({"ok": True, "bt_pairing_open": False})

    async def _handle_disconnect(self, _request: web.Request) -> web.Response:
        await self._bt.disconnect_current()
        return web.json_response({"ok": True})

    async def _handle_reconnect(self, _request: web.Request) -> web.Response:
        await self._bt.reconnect_last()
        return web.json_response({"ok": True})

    async def _handle_forget(self, _request: web.Request) -> web.Response:
        await self._bt.forget_all()
        return web.json_response({"ok": True, "status": asdict(self._status)})

    async def _handle_allow_connect(self, request: web.Request) -> web.Response:
        data = await self._json_body(request)
        raw = data.get("enabled", True)
        if isinstance(raw, str) and raw.strip().lower() in ("true", "false", "1", "0", "yes", "no"):
            enabled = raw.strip().lower() in ("true", "1", "yes")
        elif isinstance(raw, bool):
            enabled = raw
        else:
            raise _bad_request("enabled must be a boolean")
        await self._bt.set_allow_connect(enabled)
        return web.json_response({"ok": True, "allow_connect": enabled})

    async def _handle_roc_settings(self, request: web.Request) -> web.Response:
        data = await self._json_body(request)

        # Validate everything before touching the live config, so a rejected
        # request cannot leave the transport half-reconfigured.
        receiver_host: str | None = None
        if "receiver_host" in data:
            receiver_host = str(data["receiver_host"]).strip()
            if not receiver_host:
                raise _bad_request("receiver_host must not be empty")

        receiver_web_port: int | None = None
        if "receiver_web_port" in data:
            receiver_web_port = _valid_port(data["receiver_web_port"])
            if receiver_web_port is None:
                raise _bad_request("receiver_web_port must be an integer port 1-65535")

        zone: str | None = None
        custom_ports: dict[str, int] = {}
        if "target_zone" in data:
            zone = str(data["target_zone"]).lower().strip()
            if zone in ZONE_PRESETS:
                pass
            elif zone == "custom":
                for key in ("roc_source_port", "roc_repair_port", "roc_control_port"):
                    if key in data:
                        port = _valid_port(data[key])
                        if port is None:
                            raise _bad_request(f"{key} must be an integer port 1-65535")
                        custom_ports[key] = port
            else:
                raise _bad_request(
                    f"Unknown target_zone {zone!r}; "
                    f"choose one of {sorted(ZONE_PRESETS)} or 'custom'"
                )

        latency_preset: str | None = None
        if "latency_preset" in data:
            latency_preset = str(data["latency_preset"]).lower().strip()
            if latency_preset not in LATENCY_PRESETS:
                raise _bad_request(
                    f"Unknown latency_preset {latency_preset!r}; "
                    f"choose one of {sorted(LATENCY_PRESETS)}"
                )

        fec_mode: str | None = None
        if "fec_mode" in data:
            fec_mode = str(data["fec_mode"]).lower().strip()
            if fec_mode not in VALID_FEC_MODES:
                raise _bad_request(
                    f"Unknown fec_mode {fec_mode!r}; choose one of {list(VALID_FEC_MODES)}"
                )

        if receiver_host:
            self._config.receiver_host = receiver_host
        if receiver_web_port is not None:
            self._config.receiver_web_port = receiver_web_port
        if zone is not None:
            if zone in ZONE_PRESETS:
                self._config.apply_zone_preset(zone)
            else:
                self._config.target_zone = "custom"
                for key, port in custom_ports.items():
                    setattr(self._config, key, port)
        if latency_preset is not None:
            self._config.latency_preset = latency_preset
        if fec_mode is not None:
            self._config.fec_mode = fec_mode

        try:
            self._config.save_persisted_settings()
        except OSError as exc:
            return web.json_response(
                {"ok": False, "error": f"Could not save settings: {exc}"}, status=500
            )
        await self._roc.apply_and_reload(sync_receiver=True)
        return web.json_response({"ok": True, "status": asdict(self._status)})

    async def _handle_roc_restart(self, _request: web.Request) -> web.Response:
        """Manual sink restart: recovery when the UI reports connected but silent."""
        await self._roc.force_restart()
        return web.json_response({"ok": True, "status": asdict(self._status)})
