"""PipeWire ROC sink management, automatic bluez_input linking, and receiver sync."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any

import aiohttp

from .config import ZONE_PRESETS, AppStatus, BlueSpinConfig

logger = logging.getLogger(__name__)

ROC_SINK_NAME = "roc_sink"

# A wedged libpipewire-module-roc-sink keeps its process alive but spins in an
# error loop (observed: 55 % of a core, millions of xruns, no audio). A healthy
# sink sits around 13 % of one core while streaming, so a sustained load above
# this limit means the session is broken and the client must be respawned.
SINK_CPU_LIMIT = 0.35
SINK_CPU_STRIKES = 3  # consecutive 5 s samples above the limit (~15 s)

# PipeWire channel position names, in canonical order for each layout. A mismatch
# between audio.channels and audio.position makes the node fail to negotiate.
CHANNEL_POSITIONS: dict[int, tuple[str, ...]] = {
    1: ("MONO",),
    2: ("FL", "FR"),
    3: ("FL", "FR", "FC"),
    4: ("FL", "FR", "RL", "RR"),
    5: ("FL", "FR", "FC", "RL", "RR"),
    6: ("FL", "FR", "FC", "LFE", "RL", "RR"),
    7: ("FL", "FR", "FC", "LFE", "RL", "RR", "SL"),
    8: ("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR"),
}


def render_roc_sink_conf(
    *,
    receiver_host: str,
    source_port: int,
    repair_port: int,
    control_port: int,
    fec_code: str,
    zone_label: str,
    sample_rate: int = 48000,
    channels: int = 2,
) -> str:
    """Render the standalone PipeWire client config for libpipewire-module-roc-sink.

    Deliberately does not set ``node.latency``: the ROC jitter buffer lives on
    the *receiver* (``sess.latency.target``, pushed via /api/roc/config), and a
    local node.latency would add that delay a second time. Leaving it unset lets
    the graph use its quantum, as before.
    """
    if channels not in CHANNEL_POSITIONS:
        logger.warning("Unsupported channel count %s; falling back to stereo", channels)
        channels = 2
    positions = " ".join(CHANNEL_POSITIONS[channels])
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
        f"        audio.rate = {sample_rate}\n"
        f"        audio.channels = {channels}\n"
        f"        audio.position = [ {positions} ]\n"
        "        node.pause-on-idle = false\n"
        "        session.suspend-timeout-seconds = 0\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "]\n"
    )


async def _run_cmd(*args: str, timeout: float = 5.0) -> tuple[int, str, str]:
    proc: asyncio.subprocess.Process | None = None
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
        # wait_for() only cancels communicate(); the child keeps running unless
        # it is killed and reaped here.
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
        return (1, "", f"{args[0] if args else 'command'} failed: {exc}")


class RocTransportManager:
    """Manages PipeWire ROC sink, auto-linking of bluez_input, and receiver sync."""

    def __init__(self, config: BlueSpinConfig, status: AppStatus) -> None:
        self._config = config
        self.status = status
        self._proc: asyncio.subprocess.Process | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        # Bounded ring of the sink's own log lines. The process is long-lived, so
        # nobody can read() its stderr only at exit without blocking it on a full
        # pipe (which silently freezes audio).
        self._stderr_lines: collections.deque[str] = collections.deque(maxlen=40)
        self._running = False
        self._apply_lock = asyncio.Lock()
        self._default_set_for_id: int | None = None
        self._restart_failures = 0
        self._next_restart_at = 0.0
        self._last_receiver_sync: tuple[str, int, str, int, int, int] | None = None
        # Health sampling for the "process alive but spinning" failure mode.
        self._last_sink_cpu: tuple[float, float] | None = None
        self._sink_cpu_strikes = 0
        self._sink_wedge_ratio = 0.0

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

    def refresh_network_state(self) -> None:
        """Re-detect the uplink (Wi-Fi vs Ethernet) so auto presets stay honest."""
        self._sync_status_from_config()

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
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._stderr_task
            self._stderr_task = None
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
                sample_rate=self._config.sample_rate,
                channels=self._config.channels,
            )

            conf_path = self._conf_path()
            conf_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                current = conf_path.read_text(encoding="utf-8")
            except OSError:
                current = None
            conf_changed = current != conf_text
            if conf_changed:
                conf_path.write_text(conf_text, encoding="utf-8")

            # Restarting the sink drops audio for ~1 s and bounces the receiver's
            # roc-receivers service (both zones). Only do it for a real change.
            if self._pw_available():
                if conf_changed or self._roc_proc_died():
                    await self._restart_roc_proc(conf_path)
                else:
                    logger.debug("ROC sink config unchanged; not restarting")
            else:
                logger.info("PipeWire binary not found; wrote ROC config in stub mode")

            if sync_receiver:
                signature = (
                    self._config.receiver_host,
                    self._config.receiver_web_port,
                    self._config.target_zone,
                    self._config.roc_source_port,
                    latency_ms,
                    fec_code,
                )
                if signature != self._last_receiver_sync:
                    if await self._sync_receiver(latency_ms=latency_ms, fec_code=fec_code):
                        self._last_receiver_sync = signature
                else:
                    logger.debug("Receiver ROC config already in sync; skipping POST")

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """Keep reading the sink's stderr so a full pipe can never block it."""
        if proc.stderr is None:  # pragma: no cover - always PIPE here
            return
        try:
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    return
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    self._stderr_lines.append(line)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - stream closed under us
            logger.debug("roc-sink stderr reader stopped", exc_info=True)

    def _stderr_tail(self, lines: int = 5) -> str:
        return " | ".join(list(self._stderr_lines)[-lines:])

    async def _destroy_roc_nodes(self) -> None:
        """Remove every existing roc_sink node before spawning a new client.

        PipeWire can keep a killed client's node in the graph for a while. Links
        are made by node name, so the overlap must be cleared rather than raced.
        """
        if not shutil.which("pw-dump") or not shutil.which("pw-cli"):
            return
        for obj in await self._dump_pipewire():
            if obj.get("type") != "PipeWire:Interface:Node":
                continue
            props = (obj.get("info") or {}).get("props") or {}
            if props.get("node.name") != ROC_SINK_NAME:
                continue
            rc, out, err = await _run_cmd("pw-cli", "destroy", str(obj.get("id")))
            if rc == 0:
                logger.debug("Destroyed leftover %s node %s", ROC_SINK_NAME, obj.get("id"))
            else:
                logger.warning("Could not destroy leftover node %s: %s",
                               obj.get("id"), err or out)

    async def _restart_roc_proc(self, conf_path: Path) -> None:
        """Stop any previous roc-sink client process and start a fresh one."""
        await self._stop_roc_proc()
        await self._destroy_roc_nodes()
        self._stderr_lines.clear()
        self._reset_wedge_sampling()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                "pipewire",
                "-c",
                str(conf_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            self._stderr_task = asyncio.create_task(
                self._drain_stderr(self._proc), name="roc-sink-stderr"
            )
            await asyncio.sleep(0.35)
            if self._proc.returncode is not None:
                self.status.roc_last_error = (
                    f"pipewire roc-sink exited ({self._proc.returncode}): "
                    f"{self._stderr_tail()}"
                )
                logger.warning(self.status.roc_last_error)
                return
            self.status.roc_last_error = ""
            await self._reconcile_links()
        except Exception as exc:
            self.status.roc_last_error = f"Failed to start pipewire roc-sink: {exc}"
            logger.warning(self.status.roc_last_error)

    async def _sync_receiver(self, *, latency_ms: int, fec_code: str) -> bool:
        """Push the effective ROC settings to the receiver. Returns True on 200."""
        if self._config.target_zone not in ZONE_PRESETS:
            return False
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
                    text = await resp.text()
                    self.status.roc_receiver_synced = resp.status == 200
                    if resp.status != 200:
                        logger.warning("Receiver ROC sync returned %d: %s", resp.status, text)
                    return self.status.roc_receiver_synced
        except Exception as exc:
            self.status.roc_receiver_synced = False
            logger.warning("Could not sync ROC config to receiver %s: %s", url, exc)
            return False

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

        roc_node_ids: list[int] = []
        bluez_nodes: list[tuple[int, str, str]] = []  # (id, node_name, codec)
        links: set[tuple[int, int]] = set()
        # node id -> {audio channel: port name} for input ports. Ports and Nodes
        # arrive in arbitrary order from pw-dump, so collect both and join later.
        in_ports: dict[int, dict[str, str]] = {}

        for obj in objects:
            otype = obj.get("type")
            props = (obj.get("info") or {}).get("props") or {}
            if otype == "PipeWire:Interface:Node":
                name = str(props.get("node.name", ""))
                if name == ROC_SINK_NAME:
                    try:
                        roc_node_ids.append(int(obj["id"]))
                    except (KeyError, TypeError, ValueError):
                        continue
                elif name.startswith("bluez_input"):
                    codec = str(props.get("api.bluez5.codec", "")).upper() or "A2DP"
                    bluez_nodes.append((int(obj["id"]), name, codec))
            elif otype == "PipeWire:Interface:Port":
                if props.get("port.direction") != "in":
                    continue
                channel = props.get("audio.channel")
                node_id = props.get("node.id")
                port_name = props.get("port.name")
                if channel and node_id is not None and port_name:
                    try:
                        in_ports.setdefault(int(node_id), {})[str(channel)] = str(port_name)
                    except (TypeError, ValueError):
                        continue
            elif otype == "PipeWire:Interface:Link":
                info = obj.get("info") or {}
                out_node = info.get("output-node-id")
                in_node = info.get("input-node-id")
                if out_node is not None and in_node is not None:
                    links.add((int(out_node), int(in_node)))

        # A killed roc-sink client can leave its node behind. Links are made by
        # node *name*, so a duplicate would send audio into the dead node while
        # every status field still looks healthy. Keep the newest, destroy the rest.
        roc_node_id = max(roc_node_ids) if roc_node_ids else None
        stale_ids = sorted(roc_node_ids)[:-1]
        if stale_ids and shutil.which("pw-cli"):
            for stale_id in stale_ids:
                logger.warning("Destroying stale %s node %s (keeping %s)",
                               ROC_SINK_NAME, stale_id, roc_node_id)
                rc, out, err = await _run_cmd("pw-cli", "destroy", str(stale_id))
                if rc != 0:
                    logger.warning("Could not destroy node %s: %s", stale_id, err or out)

        self.status.roc_sink_ready = roc_node_id is not None

        needs_default = roc_node_id is not None and roc_node_id != self._default_set_for_id
        if needs_default and shutil.which("wpctl"):
            await _run_cmd("wpctl", "set-default", str(roc_node_id))
            self._default_set_for_id = roc_node_id

        if not bluez_nodes or roc_node_id is None:
            self.status.roc_linked = False
            return

        linked_any = False
        roc_ports = in_ports.get(roc_node_id, {})
        for bz_id, bz_name, codec in bluez_nodes:
            if self.status.bt_connected:
                self.status.bt_codec = codec
            if (bz_id, roc_node_id) in links:
                linked_any = True
                continue
            if shutil.which("pw-link"):
                for ch in ("FL", "FR"):
                    # libpipewire-module-roc-sink names its input ports
                    # send_FL/send_FR (older builds used input_FL/input_FR).
                    target_port = roc_ports.get(ch) or f"send_{ch}"
                    rc, out, err = await _run_cmd(
                        "pw-link",
                        f"{bz_name}:output_{ch}",
                        f"{ROC_SINK_NAME}:{target_port}",
                    )
                    if rc != 0:
                        logger.debug(
                            "pw-link %s -> %s failed: %s", ch, target_port, err or out
                        )
                linked_any = True

        self.status.roc_linked = linked_any

    def _pw_available(self) -> bool:
        return bool(shutil.which("pipewire") and shutil.which("pw-dump"))

    def _roc_proc_died(self) -> bool:
        """True when the roc-sink client should be running but is not."""
        if not self._pw_available():
            return False  # stub mode: nothing was ever started
        if self._proc is None:
            return True
        return self._proc.returncode is not None

    def _sink_cpu_seconds(self) -> float | None:
        """Total CPU time consumed by the sink process, in seconds."""
        pid = getattr(self._proc, "pid", None) if self._proc is not None else None
        if pid is None:
            return None
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            fields = raw.rsplit(")", 1)[1].split()
            ticks = int(fields[11]) + int(fields[12])  # utime + stime
        except (OSError, IndexError, ValueError):
            return None
        clock = 100.0
        sysconf = getattr(os, "sysconf", None)
        if sysconf is not None:
            with contextlib.suppress(ValueError, OSError):
                clock = float(sysconf("SC_CLK_TCK"))
        return ticks / clock

    def _sink_is_wedged(self) -> bool:
        """Detect a live but spinning sink while audio is supposed to flow.

        The process never exits in this failure mode (millions of module errors,
        no audio), so ``_roc_proc_died`` cannot see it. Sustained CPU above the
        healthy range for a few samples is the reliable signal.
        """
        if self._proc is None or self._proc.returncode is not None:
            self._reset_wedge_sampling()
            return False
        if not self.status.bt_streaming:
            # The sink is allowed to be idle/quiet when nothing is streaming.
            self._reset_wedge_sampling()
            return False

        sample = self._sink_cpu_seconds()
        now = time.monotonic()
        if sample is None:
            return False
        previous = self._last_sink_cpu
        self._last_sink_cpu = (now, sample)
        if previous is None:
            return False

        elapsed = now - previous[0]
        if elapsed < 1.0:
            return False
        load = max(0.0, (sample - previous[1]) / elapsed)
        if load > SINK_CPU_LIMIT:
            self._sink_cpu_strikes += 1
            self._sink_wedge_ratio = load
        else:
            self._sink_cpu_strikes = 0
        if self._sink_cpu_strikes < SINK_CPU_STRIKES:
            return False

        logger.warning(
            "roc-sink has been spinning at %.0f%% CPU for %d samples while "
            "streaming; it will be restarted",
            load * 100,
            self._sink_cpu_strikes,
        )
        self._reset_wedge_sampling()
        return True

    def _reset_wedge_sampling(self) -> None:
        self._last_sink_cpu = None
        self._sink_cpu_strikes = 0

    async def _ensure_roc_proc_running(self) -> None:
        """Restart the sink if it exited, or if it is alive but wedged."""
        died = self._roc_proc_died()
        wedged = False if died else self._sink_is_wedged()
        if not died and not wedged:
            if self._restart_failures:
                logger.info("roc-sink client is healthy again after %d restart(s)",
                            self._restart_failures)
                self._restart_failures = 0
                self._next_restart_at = 0.0
            return
        if time.monotonic() < self._next_restart_at:
            return
        async with self._apply_lock:
            if not self._roc_proc_died() and not wedged:
                return
            if wedged:
                self.status.roc_last_error = (
                    f"roc-sink wedged ({self._sink_wedge_ratio:.0%} CPU while "
                    "streaming); restarted automatically"
                )
                logger.warning(self.status.roc_last_error)
            else:
                code = self._proc.returncode if self._proc else None
                logger.warning("roc-sink client is not running (exit=%s); restarting", code)
            await self._restart_roc_proc(self._conf_path())
            if self._proc is not None and self._proc.returncode is None:
                self._restart_failures = 0
                return
            # The new process died immediately: stop hammering the CPU every 5 s
            # and surface it instead of spinning.
            self._restart_failures += 1
            backoff = min(300.0, 30.0 * self._restart_failures)
            self._next_restart_at = time.monotonic() + backoff
            if self._restart_failures >= 3:
                self.status.roc_last_error = (
                    f"roc-sink exited {self._restart_failures} times in a row "
                    f"(retrying in {int(backoff)} s): {self._stderr_tail()}"
                )
                logger.error(self.status.roc_last_error)

    async def force_restart(self) -> None:
        """Manual escape hatch: respawn the sink without touching the receiver."""
        async with self._apply_lock:
            logger.info("Restarting the ROC sink on request")
            self._reset_wedge_sampling()
            await self._restart_roc_proc(self._conf_path())

    async def periodic_sync(self) -> None:
        """Keep receiver state honest and rebuild the session after a reboot.

        A receiver reboot tears down the ROC session; the sender can stay busy
        but silent. Re-posting the settings is a cheap no-op when nothing
        changed, and a successful post after a failure triggers a sink restart.
        """
        latency_ms, fec_code = self._sync_status_from_config()
        was_synced = self.status.roc_receiver_synced
        if await self._sync_receiver(latency_ms=latency_ms, fec_code=fec_code):
            self._last_receiver_sync = (
                self._config.receiver_host,
                self._config.receiver_web_port,
                self._config.target_zone,
                self._config.roc_source_port,
                latency_ms,
                fec_code,
            )
            if not was_synced:
                logger.info("Receiver is reachable again; rebuilding the ROC session")
                await self.force_restart()

    async def _watch_loop(self) -> None:
        delay = 5.0
        while self._running:
            try:
                await self._ensure_roc_proc_running()
                await self._reconcile_links()
                delay = 5.0
            except Exception as exc:
                delay = min(60.0, delay * 2)
                logger.warning("PipeWire ROC watch error (%s); retrying in %ss",
                               exc, int(delay))
            await asyncio.sleep(delay)
