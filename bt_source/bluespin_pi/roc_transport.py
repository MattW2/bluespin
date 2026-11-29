"""PipeWire ROC sink management, automatic bluez_input linking, and receiver sync."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import shutil
from typing import Any

import aiohttp

from .config import ZONE_PRESETS, AppStatus, BlueSpinConfig

logger = logging.getLogger(__name__)

ROC_SINK_NAME = "roc_sink"


def render_roc_sink_conf(
    *,
    receiver_host: str,
    source_port: int,
    repair_port: int,
    control_port: int,
    fec_code: str,
    zone_label: str,
) -> str:
    """Render standalone PipeWire client config loading libpipewire-module-roc-sink."""
    return (
        "# Managed by BlueSpin ROC\n"
        "context.properties = {\n"
        "  core.daemon = false\n"
        "  core.name = bluespin-roc-sink\n"
        "}\n\n"
        "context.spa-libs = {\n"
        "  audio.convert.* = audioconvert/libspa-audioconvert\n"
        "  support.*       = support/libspa-support\n"
        "}\n\n"
        "context.modules = [\n"
        "  { name = libpipewire-module-protocol-native }\n"
        "  { name = libpipewire-module-client-node }\n"
        "  { name = libpipewire-module-adapter }\n"
        "  {\n"
        "    name = libpipewire-module-roc-sink\n"
        "    args = {\n"
        f'      fec.code = "{fec_code}"\n'
        f'      remote.ip = "{receiver_host}"\n'
        f"      remote.source.port = {source_port}\n"
        f"      remote.repair.port = {repair_port}\n"
        f"      remote.control.port = {control_port}\n"
        f'      sink.name = "{ROC_SINK_NAME}"\n'
        "      sink.props = {\n"
        f'        node.name = "{ROC_SINK_NAME}"\n'
        f'        node.description = "ROC Network Sink ({zone_label})"\n'
        "        audio.rate = 48000\n"
        "        audio.channels = 2\n"
        "        audio.position = [ FL FR ]\n"
        '        node.latency = "1024/48000"\n'
        "        node.pause-on-idle = false\n"
        "        session.suspend-timeout-seconds = 0\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "]\n"
    )


async def _run_cmd(*args: str, timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return (
            proc.returncode or 0,
            stdout.decode(errors="replace").strip(),
            stderr.decode(errors="replace").strip(),
        )
    except Exception as exc:
        return (1, "", str(exc))


class RocTransportManager:
    """Manages PipeWire ROC sink, auto-linking of bluez_input, and receiver sync."""

    def __init__(self, config: BlueSpinConfig, status: AppStatus) -> None:
        self._config = config
        self.status = status
        self._proc: asyncio.subprocess.Process | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._running = False
        self._apply_lock = asyncio.Lock()
        self._default_set_for_id: int | None = None

    def _conf_path(self) -> Path:
        xdg_conf = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg_conf) if xdg_conf else (Path.home() / ".config")
        return base / "pipewire" / "roc-sink.conf"

    def _sync_status_from_config(self) -> tuple[int, str]:
        latency_ms, fec_code, iface, is_wifi = self._config.resolve_roc_params()
        zone_info = ZONE_PRESETS.get(self._config.target_zone)
        zone_label = zone_info["label"] if zone_info else "Custom"

        self.status.net_interface = iface
        self.status.net_is_wifi = is_wifi
        self.status.roc_target_zone = self._config.target_zone
        self.status.roc_target_zone_label = zone_label
        self.status.roc_receiver_host = self._config.receiver_host
        self.status.roc_source_port = self._config.roc_source_port
        self.status.roc_repair_port = self._config.roc_repair_port
        self.status.roc_control_port = self._config.roc_control_port
        self.status.roc_latency_preset = self._config.latency_preset
        self.status.roc_effective_latency_ms = latency_ms
        self.status.roc_fec_mode = self._config.fec_mode
        self.status.roc_fec_code = fec_code
        return latency_ms, fec_code

    async def start(self) -> None:
        self._running = True
        await self.apply_and_reload(sync_receiver=True)
        self._watch_task = asyncio.create_task(self._watch_loop(), name="roc-link-watch")

    async def stop(self) -> None:
        self._running = False
        if self._watch_task is not None:
            self._watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watch_task
            self._watch_task = None
        await self._stop_roc_proc()

    async def _stop_roc_proc(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except TimeoutError:
                self._proc.kill()
        self._proc = None

    async def apply_and_reload(self, *, sync_receiver: bool = True) -> None:
        async with self._apply_lock:
            latency_ms, fec_code = self._sync_status_from_config()
            conf_text = render_roc_sink_conf(
                receiver_host=self._config.receiver_host,
                source_port=self._config.roc_source_port,
                repair_port=self._config.roc_repair_port,
                control_port=self._config.roc_control_port,
                fec_code=fec_code,
                zone_label=self.status.roc_target_zone_label,
            )

            conf_path = self._conf_path()
            conf_path.parent.mkdir(parents=True, exist_ok=True)
            conf_path.write_text(conf_text, encoding="utf-8")

            if shutil.which("pipewire") and shutil.which("pw-dump"):
                await self._restart_roc_proc(conf_path)
            else:
                logger.info("PipeWire binary not found; wrote ROC config in stub mode")

            if sync_receiver:
                await self._sync_receiver(latency_ms=latency_ms, fec_code=fec_code)

    async def _restart_roc_proc(self, conf_path: Path) -> None:
        """Stop any previous roc-sink client process and start a fresh one."""
        await self._stop_roc_proc()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                "pipewire",
                "-c",
                str(conf_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.sleep(0.35)
            if self._proc.returncode is not None:
                err_bytes = await self._proc.stderr.read() if self._proc.stderr else b""
                self.status.roc_last_error = (
                    f"pipewire roc-sink exited ({self._proc.returncode}): "
                    f"{err_bytes.decode(errors='replace').strip()}"
                )
                logger.warning(self.status.roc_last_error)
                return
            self.status.roc_last_error = ""
            await self._reconcile_links()
        except Exception as exc:
            self.status.roc_last_error = f"Failed to start pipewire roc-sink: {exc}"
            logger.warning(self.status.roc_last_error)

    async def _sync_receiver(self, *, latency_ms: int, fec_code: str) -> None:
        if self._config.target_zone not in ZONE_PRESETS:
            return
        url = (
            f"http://{self._config.receiver_host}:{self._config.receiver_web_port}"
            "/api/roc/config"
        )
        payload = {
            "zone": self._config.target_zone,
            "latency_ms": latency_ms,
            "fec_code": fec_code,
        }
        try:
            timeout = aiohttp.ClientTimeout(total=3.0)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=payload) as resp:
                    self.status.roc_receiver_synced = resp.status == 200
                    if resp.status != 200:
                        text = await resp.text()
                        logger.warning("Receiver ROC sync returned %d: %s", resp.status, text)
        except Exception as exc:
            self.status.roc_receiver_synced = False
            logger.warning("Could not sync ROC config to receiver %s: %s", url, exc)

    async def _dump_pipewire(self) -> list[dict[str, Any]]:
        if not shutil.which("pw-dump"):
            return []
        rc, out, _ = await _run_cmd("pw-dump", timeout=4.0)
        if rc != 0 or not out:
            return []
        try:
            data = json.loads(out)
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []

    async def _reconcile_links(self) -> None:
        objects = await self._dump_pipewire()
        if not objects:
            return

        roc_node_id: int | None = None
        bluez_nodes: list[tuple[int, str, str]] = []  # (id, node_name, codec)
        roc_in_ports: dict[str, int] = {}
        links: set[tuple[int, int]] = set()

        for obj in objects:
            otype = obj.get("type")
            props = (obj.get("info") or {}).get("props") or {}
            if otype == "PipeWire:Interface:Node":
                name = str(props.get("node.name", ""))
                if name == ROC_SINK_NAME:
                    roc_node_id = obj.get("id")
                elif name.startswith("bluez_input"):
                    codec = str(props.get("api.bluez5.codec", "")).upper() or "A2DP"
                    bluez_nodes.append((int(obj["id"]), name, codec))
            elif otype == "PipeWire:Interface:Port":
                node_id = props.get("node.id")
                direction = props.get("port.direction")
                chan = props.get("audio.channel")
                if node_id is not None and direction == "in" and chan:
                    if roc_node_id is not None and int(node_id) == roc_node_id:
                        roc_in_ports[str(chan)] = int(obj["id"])
            elif otype == "PipeWire:Interface:Link":
                info = obj.get("info") or {}
                out_node = info.get("output-node-id")
                in_node = info.get("input-node-id")
                if out_node is not None and in_node is not None:
                    links.add((int(out_node), int(in_node)))

        self.status.roc_sink_ready = roc_node_id is not None

        if roc_node_id is not None and roc_node_id != self._default_set_for_id and shutil.which("wpctl"):
            await _run_cmd("wpctl", "set-default", str(roc_node_id))
            self._default_set_for_id = roc_node_id

        if not bluez_nodes or roc_node_id is None:
            self.status.roc_linked = False
            return

        linked_any = False
        for bz_id, bz_name, codec in bluez_nodes:
            if self.status.bt_connected:
                self.status.bt_codec = codec
            if (bz_id, roc_node_id) in links:
                linked_any = True
                continue
            if shutil.which("pw-link"):
                for ch in ("FL", "FR"):
                    await _run_cmd(
                        "pw-link",
                        f"{bz_name}:output_{ch}",
                        f"{ROC_SINK_NAME}:input_{ch}",
                    )
                linked_any = True

        self.status.roc_linked = linked_any

    async def _watch_loop(self) -> None:
        while self._running:
            try:
                await self._reconcile_links()
            except Exception:
                logger.debug("PipeWire ROC watch error", exc_info=True)
            await asyncio.sleep(5.0)
