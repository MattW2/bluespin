"""Configuration, zone presets, network auto-detection, and live status models."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import struct
import sys
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_TRUE_VALUES = ("1", "true", "yes", "on")
_FALSE_VALUES = ("0", "false", "no", "off")

# settings.json is written from both the aiohttp handlers and the BlueZ D-Bus
# thread, so writers must not interleave.
_SETTINGS_LOCK = threading.Lock()


def env_bool(name: str, default: bool) -> bool:
    """Parse a boolean environment variable without crashing on typos."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    logger.warning("%s=%r is not a boolean; keeping %s", name, raw, default)
    return default


def _persisted_bool(key: str, raw: object, current: bool) -> bool:
    """Coerce a hand-edited settings.json boolean without trusting bool(str)."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in _TRUE_VALUES:
            return True
        if value in _FALSE_VALUES:
            return False
    logger.warning("settings.json %s=%r is not a boolean; keeping %s", key, raw, current)
    return current


def env_int(name: str, default: int, *, base: int = 10, minimum: int | None = None,
            maximum: int | None = None) -> int:
    """Parse an integer environment variable, logging (not raising) on bad input."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip(), base)
    except ValueError:
        logger.warning("%s=%r is not an integer; keeping %s", name, raw, default)
        return default
    if minimum is not None and value < minimum:
        logger.warning("%s=%s below minimum %s; using minimum", name, value, minimum)
        return minimum
    if maximum is not None and value > maximum:
        logger.warning("%s=%s above maximum %s; using maximum", name, value, maximum)
        return maximum
    return value


DEFAULT_ZONE_PRESETS: dict[str, dict[str, Any]] = {
    "kitchen": {
        "label": "Kitchen Media",
        "source_port": 10001,
        "repair_port": 10002,
        "control_port": 10003,
    },
    "deck": {
        "label": "Deck Media",
        "source_port": 10011,
        "repair_port": 10012,
        "control_port": 10013,
    },
}


def parse_zone_presets(raw: str) -> dict[str, dict[str, Any]]:
    """Parse BLUESPIN_ZONE_PRESETS (JSON) without crashing on bad input.

    `fleet deploy source` publishes zones.toml as a compact JSON object so the
    source package learns new zones without a code change. An empty or invalid
    value falls back to the built-in presets.
    """
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        logger.warning("BLUESPIN_ZONE_PRESETS is not valid JSON (%s); using defaults", exc)
        return {}
    if not isinstance(data, dict):
        logger.warning("BLUESPIN_ZONE_PRESETS must be a JSON object; using defaults")
        return {}

    presets: dict[str, dict[str, Any]] = {}
    for key, value in data.items():
        zone = str(key).strip().lower()
        if not zone or not isinstance(value, dict):
            continue
        ports: dict[str, int] = {}
        for port_key in ("source_port", "repair_port", "control_port"):
            try:
                port = int(value[port_key])
            except (KeyError, TypeError, ValueError):
                logger.warning(
                    "BLUESPIN_ZONE_PRESETS[%r].%s is not a port; skipping zone",
                    key, port_key,
                )
                ports = {}
                break
            if not 1 <= port <= 65535:
                logger.warning(
                    "BLUESPIN_ZONE_PRESETS[%r].%s is out of range; skipping zone",
                    key, port_key,
                )
                ports = {}
                break
            ports[port_key] = port
        if not ports:
            continue
        presets[zone] = {
            "label": str(value.get("label") or zone.replace("_", " ").title()),
            **ports,
        }
    return presets


ZONE_PRESETS: dict[str, dict[str, Any]] = (
    parse_zone_presets(os.environ.get("BLUESPIN_ZONE_PRESETS", "")) or DEFAULT_ZONE_PRESETS
)

LATENCY_PRESETS: dict[str, int | None] = {
    "auto": None,
    "low": 20,
    "balanced": 40,
    "wifi": 80,
    "robust": 200,
}

# A 2.4/5 GHz link under -67 dBm shows multi-hundred-ms stalls and packet loss
# (measured: 152 ms RTT spikes at -70 dBm), which overruns a 100 ms ROC jitter
# buffer. In auto mode, weak Wi-Fi therefore gets a 200 ms buffer.
WEAK_WIFI_DBM = -67
WEAK_WIFI_LATENCY_MS = 200
AUTO_WIFI_LATENCY_MS = 100

VALID_FEC_MODES = ("auto", "disable", "rs8m")


def parse_wireless_level(text: str, iface: str) -> int | None:
    """Return the dBm level for ``iface`` from /proc/net/wireless text."""
    for line in text.splitlines()[2:]:
        name, _, rest = line.partition(":")
        if name.strip() != iface:
            continue
        fields = rest.split()
        if len(fields) < 3:
            return None
        try:
            level = int(float(fields[2]))
        except ValueError:
            return None
        # -256 / -32768 are the kernel's "unknown" markers.
        if level <= -200:
            return None
        return level
    return None


def wifi_signal_dbm(iface: str) -> int | None:
    """Current dBm for a wireless interface, or None when unknown/offline."""
    try:
        text = Path("/proc/net/wireless").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return parse_wireless_level(text, iface)



def detect_local_ip(target_host: str = "192.168.1.17") -> str:
    """Return the primary outbound IPv4 address toward target_host without sending packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((target_host, 80))
            return str(sock.getsockname()[0])
    except OSError:
        return "No Net"


def _read_sysfs(path: Path) -> str:
    """Read a sysfs attribute, returning "" when absent or unreadable (never raises)."""
    try:
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def _hex_to_ip(raw: str) -> str:
    value = int(raw, 16)
    packed = struct.pack("!L", value) if sys.byteorder == "big" else struct.pack("<L", value)
    return socket.inet_ntoa(packed)


def interface_for_target(routes: list[tuple[str, str, str, int]], target_ip: str) -> str | None:
    """Longest-prefix match of target_ip against parsed /proc/net/route entries.

    ``routes`` items are (interface, destination, mask, metric) as dotted-quad strings.
    """
    try:
        target = socket.inet_aton(target_ip)
    except OSError:
        return None
    best: tuple[int, int, str] | None = None
    for iface, dest, mask, metric in routes:
        dest_bytes = socket.inet_aton(dest)
        mask_bytes = socket.inet_aton(mask)
        matched = bytes(a & b for a, b in zip(target, mask_bytes, strict=True))
        if matched != dest_bytes:
            continue
        prefix = sum(bin(byte).count("1") for byte in mask_bytes)
        key = (-prefix, metric, iface)
        if best is None or key < best:
            best = key
    return None if best is None else best[2]


def _load_kernel_routes() -> list[tuple[str, str, str, int]]:
    """Parse /proc/net/route into (iface, destination, mask, metric) dotted-quad rows."""
    text = _read_sysfs(Path("/proc/net/route"))
    if not text:
        return []
    rows: list[tuple[str, str, str, int]] = []
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 8:
            continue
        try:
            rows.append(
                (fields[0], _hex_to_ip(fields[1]), _hex_to_ip(fields[7]), int(fields[6]))
            )
        except (ValueError, OSError):
            continue
    return rows


def _interface_is_wifi(iface_path: Path) -> bool:
    wireless = (iface_path / "wireless").is_dir()
    phy80211 = (iface_path / "phy80211").exists()
    return wireless or phy80211 or iface_path.name.startswith("wl")


def detect_outbound_interface(target_host: str = "192.168.1.17") -> tuple[str, bool]:
    """Return (interface_name, is_wifi) for the active route to target_host."""
    local_ip = detect_local_ip(target_host)
    if local_ip == "No Net":
        return ("unknown", True)

    routes = _load_kernel_routes()
    iface_name: str | None = None
    if routes:
        iface_name = interface_for_target(routes, target_host)
    if iface_name is None:
        # Fallback: first up interface, preferring one with a wired carrier.
        net_dir = Path("/sys/class/net")
        if not net_dir.is_dir():  # pragma: no cover - non-Linux dev environments
            return ("unknown", True)
        for iface_path in sorted(net_dir.iterdir()):
            if iface_path.name == "lo":
                continue
            if _read_sysfs(iface_path / "operstate") != "up":
                continue
            if not _interface_is_wifi(iface_path) and _read_sysfs(iface_path / "carrier") != "1":
                continue
            iface_name = iface_path.name
            break
    if iface_name is None:
        return ("eth0", False)

    iface_path = Path("/sys/class/net") / iface_name
    if not iface_path.is_dir():
        return (iface_name, iface_name.startswith("wl"))
    return (iface_name, _interface_is_wifi(iface_path))


@dataclass(slots=True)
class BlueSpinConfig:
    """Runtime configuration loaded from environment variables and persisted settings.json."""

    friendly_name: str = "BlueSpin Kitchen"
    web_port: int = 8080
    data_dir: Path = Path("/var/lib/bluespin")
    log_level: str = "INFO"
    # Stable identity for Home Assistant's device registry (machine-id by default).
    device_id: str = ""
    # Optional BlueZ controller override ("hci1" or "/org/bluez/hci1"). Empty
    # means "pick the USB adapter, else whatever exists".
    adapter: str = ""

    # PipeWire / ROC network transport
    receiver_host: str = "192.168.1.17"
    receiver_web_port: int = 80
    target_zone: str = "kitchen"  # kitchen | deck | custom
    roc_source_port: int = 10001
    roc_repair_port: int = 10002
    roc_control_port: int = 10003
    latency_preset: str = "auto"  # auto | low | balanced | wifi
    fec_mode: str = "auto"  # auto | disable | rs8m
    sample_rate: int = 48000
    channels: int = 2

    # Bluetooth settings
    pairing_window_s: int = 120
    allow_device_connect: bool = True

    @property
    def settings_path(self) -> Path:
        return self.data_dir / "settings.json"

    def ensure_device_id(self) -> str:
        """Return a stable device id, generating and persisting one if needed.

        Prefers BLUESPIN_DEVICE_ID, then /etc/machine-id (stable per install),
        then a UUID stored in settings.json (non-Linux dev machines).
        """
        if self.device_id:
            return self.device_id
        machine_id = _read_sysfs(Path("/etc/machine-id"))
        if machine_id:
            self.device_id = machine_id
        else:
            self.device_id = uuid.uuid4().hex
            with contextlib.suppress(OSError):
                self.save_persisted_settings()
        return self.device_id

    def apply_zone_preset(self, zone: str) -> None:
        zone_key = zone.lower().strip()
        if zone_key in ZONE_PRESETS:
            preset = ZONE_PRESETS[zone_key]
            self.target_zone = zone_key
            self.roc_source_port = int(preset["source_port"])
            self.roc_repair_port = int(preset["repair_port"])
            self.roc_control_port = int(preset["control_port"])
        else:
            self.target_zone = "custom"

    def resolve_roc_params(self) -> tuple[int, str, str, bool]:
        """Return (effective_latency_ms, fec_code, net_interface, is_wifi)."""
        iface, is_wifi = detect_outbound_interface(self.receiver_host)

        preset_ms = LATENCY_PRESETS.get(self.latency_preset)
        if preset_ms is not None:
            latency_ms = preset_ms
        elif is_wifi:
            level = wifi_signal_dbm(iface)
            if level is not None and level <= WEAK_WIFI_DBM:
                latency_ms = WEAK_WIFI_LATENCY_MS
                logger.debug(
                    "Weak Wi-Fi on %s (%d dBm); using a %d ms ROC buffer",
                    iface, level, latency_ms,
                )
            else:
                latency_ms = AUTO_WIFI_LATENCY_MS
        else:
            latency_ms = 20

        if self.fec_mode in ("disable", "rs8m"):
            fec_code = self.fec_mode
        else:
            fec_code = "rs8m" if is_wifi else "disable"

        return latency_ms, fec_code, iface, is_wifi

    def load_persisted_settings(self) -> None:
        if not self.settings_path.exists():
            return
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("Ignoring unreadable settings file %s", self.settings_path)
            return
        if not isinstance(data, dict):
            logger.warning("Ignoring malformed settings file %s (not an object)",
                           self.settings_path)
            return

        def _port(key: str, current: int) -> int:
            raw = data.get(key, current)
            try:
                value = int(raw)
            except (TypeError, ValueError):
                logger.warning("settings.json %s=%r is not a port; keeping %s", key, raw, current)
                return current
            if not 1 <= value <= 65535:
                logger.warning("settings.json %s=%s out of range; keeping %s", key, value, current)
                return current
            return value

        if "receiver_host" in data and data["receiver_host"]:
            self.receiver_host = str(data["receiver_host"]).strip()
        if "receiver_web_port" in data:
            self.receiver_web_port = _port("receiver_web_port", self.receiver_web_port)
        if "target_zone" in data:
            zone = str(data["target_zone"]).lower().strip()
            if zone in ZONE_PRESETS:
                self.apply_zone_preset(zone)
            else:
                self.target_zone = "custom"
                self.roc_source_port = _port("roc_source_port", self.roc_source_port)
                self.roc_repair_port = _port("roc_repair_port", self.roc_repair_port)
                self.roc_control_port = _port("roc_control_port", self.roc_control_port)
        if "latency_preset" in data and str(data["latency_preset"]).lower() in LATENCY_PRESETS:
            self.latency_preset = str(data["latency_preset"]).lower()
        if "fec_mode" in data and str(data["fec_mode"]).lower() in VALID_FEC_MODES:
            self.fec_mode = str(data["fec_mode"]).lower()
        if "allow_device_connect" in data:
            self.allow_device_connect = _persisted_bool(
                "allow_device_connect", data["allow_device_connect"], self.allow_device_connect
            )
        if "device_id" in data and not self.device_id:
            self.device_id = str(data["device_id"]).strip()

    def save_persisted_settings(self) -> None:
        """Write settings.json atomically, tolerating concurrent writers.

        Both the BlueZ D-Bus thread (allow-connect toggle) and the aiohttp
        handlers can save; a shared fixed temp name would let one replace
        clobber the other's half-written file.
        """
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "device_id": self.device_id,
            "receiver_host": self.receiver_host,
            "receiver_web_port": self.receiver_web_port,
            "target_zone": self.target_zone,
            "roc_source_port": self.roc_source_port,
            "roc_repair_port": self.roc_repair_port,
            "roc_control_port": self.roc_control_port,
            "latency_preset": self.latency_preset,
            "fec_mode": self.fec_mode,
            "allow_device_connect": self.allow_device_connect,
        }
        text = json.dumps(payload, indent=2) + "\n"
        with _SETTINGS_LOCK:
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.data_dir), prefix=".settings.", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, self.settings_path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise

    @classmethod
    def from_env(cls) -> BlueSpinConfig:
        """Build configuration from BLUESPIN_* environment variables and persisted overrides."""
        default_name = f"BlueSpin {socket.gethostname()}"
        latency_preset = os.environ.get("BLUESPIN_LATENCY_PRESET", "auto").strip().lower()
        if latency_preset not in LATENCY_PRESETS:
            logger.warning(
                "BLUESPIN_LATENCY_PRESET=%r is not one of %s; using 'auto'",
                latency_preset, sorted(LATENCY_PRESETS),
            )
            latency_preset = "auto"
        fec_mode = os.environ.get("BLUESPIN_FEC_MODE", "auto").strip().lower()
        if fec_mode not in VALID_FEC_MODES:
            logger.warning(
                "BLUESPIN_FEC_MODE=%r is not one of %s; using 'auto'",
                fec_mode, list(VALID_FEC_MODES),
            )
            fec_mode = "auto"

        cfg = cls(
            friendly_name=os.environ.get("BLUESPIN_NAME") or default_name,
            web_port=env_int("BLUESPIN_WEB_PORT", 8080, minimum=1, maximum=65535),
            data_dir=Path(os.environ.get("BLUESPIN_DATA_DIR", "/var/lib/bluespin")),
            log_level=os.environ.get("BLUESPIN_LOG_LEVEL", "INFO"),
            receiver_host=os.environ.get("BLUESPIN_RECEIVER_HOST", "192.168.1.17").strip(),
            receiver_web_port=env_int("BLUESPIN_RECEIVER_WEB_PORT", 80, minimum=1, maximum=65535),
            target_zone=os.environ.get("BLUESPIN_TARGET_ZONE", "kitchen").strip().lower(),
            roc_source_port=env_int("BLUESPIN_ROC_SOURCE_PORT", 10001, minimum=1, maximum=65535),
            roc_repair_port=env_int("BLUESPIN_ROC_REPAIR_PORT", 10002, minimum=1, maximum=65535),
            roc_control_port=env_int("BLUESPIN_ROC_CONTROL_PORT", 10003, minimum=1, maximum=65535),
            latency_preset=latency_preset,
            fec_mode=fec_mode,
            sample_rate=env_int("BLUESPIN_SAMPLE_RATE", 48000, minimum=8000, maximum=192000),
            channels=env_int("BLUESPIN_CHANNELS", 2, minimum=1, maximum=8),
            pairing_window_s=env_int("BLUESPIN_PAIRING_WINDOW_S", 120, minimum=5, maximum=3600),
            allow_device_connect=env_bool("BLUESPIN_ALLOW_CONNECT", True),
            device_id=(
                os.environ.get("BLUESPIN_DEVICE_ID", "").strip()
                or _read_sysfs(Path("/etc/machine-id"))
            ),
            adapter=os.environ.get("BLUESPIN_ADAPTER", "").strip(),
        )
        if cfg.target_zone in ZONE_PRESETS:
            cfg.apply_zone_preset(cfg.target_zone)
        cfg.load_persisted_settings()
        return cfg


@dataclass(slots=True)
class AppStatus:
    """Shared live status snapshot for Web UI and Home Assistant."""

    friendly_name: str = "BlueSpin Kitchen"
    ip_address: str = "No Net"
    net_interface: str = "unknown"
    net_is_wifi: bool = True
    # Uplink details for the dashboard (Wi-Fi SSID/band/signal, Ethernet speed)
    net_ssid: str = ""
    net_band: str = ""
    net_channel: int | None = None
    net_signal_dbm: int | None = None
    net_signal_pct: int | None = None
    net_link_mbps: int | None = None
    net_speed_mbps: int | None = None

    # Identity for Home Assistant (device registry) and discovery
    device_id: str = ""
    hostname: str = ""
    manufacturer: str = "BlueSpin"
    model: str = "ROC Source"
    api_version: int = 1
    zone_options: list[str] = field(default_factory=list)
    latency_options: list[str] = field(default_factory=list)
    fec_options: list[str] = field(default_factory=list)

    # Bluetooth state
    bt_connected: bool = False
    bt_streaming: bool = False
    bt_pairing_open: bool = False
    bt_pairing_remaining_s: int = 0
    bt_allow_connect: bool = True
    bt_device_name: str = "None"
    bt_device_mac: str = ""
    bt_codec: str = "Idle"
    bt_volume_pct: int = 75
    bt_paired_count: int = 0
    bt_paired_devices: list[str] = field(default_factory=list)
    bt_adapter: str = ""
    audio_level_pct: float = 0.0

    # ROC network transport state
    roc_target_zone: str = "kitchen"
    roc_target_zone_label: str = "Kitchen Media"
    roc_receiver_host: str = "192.168.1.17"
    roc_source_port: int = 10001
    roc_repair_port: int = 10002
    roc_control_port: int = 10003
    roc_latency_preset: str = "auto"
    # Matches resolve_roc_params(): auto picks 100 ms when the uplink is Wi-Fi.
    roc_effective_latency_ms: int = 100
    roc_fec_mode: str = "auto"
    roc_fec_code: str = "rs8m"
    roc_sink_ready: bool = False
    roc_linked: bool = False
    roc_receiver_synced: bool = False
    roc_last_error: str = ""
