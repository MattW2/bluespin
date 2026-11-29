"""Configuration, zone presets, network auto-detection, and live status models."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import socket
from typing import Any

logger = logging.getLogger(__name__)

ZONE_PRESETS: dict[str, dict[str, Any]] = {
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

LATENCY_PRESETS: dict[str, int | None] = {
    "auto": None,
    "low": 20,
    "balanced": 40,
    "wifi": 80,
}

VALID_FEC_MODES = ("auto", "disable", "rs8m")


def detect_local_ip(target_host: str = "192.168.1.17") -> str:
    """Return the primary outbound IPv4 address toward target_host without sending packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((target_host, 80))
            return str(sock.getsockname()[0])
    except OSError:
        return "No Net"


def detect_outbound_interface(target_host: str = "192.168.1.17") -> tuple[str, bool]:
    """Return (interface_name, is_wifi) for the active route to target_host."""
    local_ip = detect_local_ip(target_host)
    if local_ip == "No Net":
        return ("unknown", True)

    net_dir = Path("/sys/class/net")
    if net_dir.is_dir():
        # Check operational interfaces; prefer matching wireless vs wired
        for iface_path in sorted(net_dir.iterdir()):
            iface = iface_path.name
            if iface == "lo":
                continue
            oper = (iface_path / "operstate").read_text(encoding="utf-8", errors="ignore").strip()
            if oper != "up":
                continue
            is_wifi = (iface_path / "wireless").is_dir() or iface.startswith("wl")
            # If wired Ethernet is up with carrier, check if it holds the route
            if not is_wifi and (iface_path / "carrier").exists():
                carrier = (iface_path / "carrier").read_text(encoding="utf-8", errors="ignore").strip()
                if carrier == "1":
                    return (iface, False)
            if is_wifi:
                return (iface, True)
    return ("eth0", False)


@dataclass(slots=True)
class BlueSpinConfig:
    """Runtime configuration loaded from environment variables and persisted settings.json."""

    friendly_name: str = "BlueSpin Kitchen"
    web_port: int = 8080
    data_dir: Path = Path("/var/lib/bluespin")
    log_level: str = "INFO"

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

    # Optional OLED (disabled by default in this phase)
    oled_enabled: bool = False
    oled_i2c_port: int = 1
    oled_i2c_address: int = 0x3C

    @property
    def settings_path(self) -> Path:
        return self.data_dir / "settings.json"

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
        if preset_ms is None:
            latency_ms = 100 if is_wifi else 20
        else:
            latency_ms = preset_ms

        if self.fec_mode == "auto":
            fec_code = "rs8m" if is_wifi else "disable"
        elif self.fec_mode in ("disable", "rs8m"):
            fec_code = self.fec_mode
        else:
            fec_code = "rs8m" if is_wifi else "disable"

        return latency_ms, fec_code, iface, is_wifi

    def load_persisted_settings(self) -> None:
        if not self.settings_path.exists():
            return
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("Ignoring unreadable settings file %s", self.settings_path)
            return

        if "receiver_host" in data and data["receiver_host"]:
            self.receiver_host = str(data["receiver_host"]).strip()
        if "receiver_web_port" in data:
            self.receiver_web_port = int(data["receiver_web_port"])
        if "target_zone" in data:
            zone = str(data["target_zone"]).lower().strip()
            if zone in ZONE_PRESETS:
                self.apply_zone_preset(zone)
            else:
                self.target_zone = "custom"
                self.roc_source_port = int(data.get("roc_source_port", self.roc_source_port))
                self.roc_repair_port = int(data.get("roc_repair_port", self.roc_repair_port))
                self.roc_control_port = int(data.get("roc_control_port", self.roc_control_port))
        if "latency_preset" in data and str(data["latency_preset"]).lower() in LATENCY_PRESETS:
            self.latency_preset = str(data["latency_preset"]).lower()
        if "fec_mode" in data and str(data["fec_mode"]).lower() in VALID_FEC_MODES:
            self.fec_mode = str(data["fec_mode"]).lower()

    def save_persisted_settings(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "receiver_host": self.receiver_host,
            "receiver_web_port": self.receiver_web_port,
            "target_zone": self.target_zone,
            "roc_source_port": self.roc_source_port,
            "roc_repair_port": self.roc_repair_port,
            "roc_control_port": self.roc_control_port,
            "latency_preset": self.latency_preset,
            "fec_mode": self.fec_mode,
        }
        self.settings_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    @classmethod
    def from_env(cls) -> BlueSpinConfig:
        """Build configuration from BLUESPIN_* environment variables and persisted overrides."""
        default_name = f"BlueSpin {socket.gethostname()}"
        cfg = cls(
            friendly_name=os.environ.get("BLUESPIN_NAME", default_name),
            web_port=int(os.environ.get("BLUESPIN_WEB_PORT", "8080")),
            data_dir=Path(os.environ.get("BLUESPIN_DATA_DIR", "/var/lib/bluespin")),
            log_level=os.environ.get("BLUESPIN_LOG_LEVEL", "INFO"),
            receiver_host=os.environ.get("BLUESPIN_RECEIVER_HOST", "192.168.1.17"),
            receiver_web_port=int(os.environ.get("BLUESPIN_RECEIVER_WEB_PORT", "80")),
            target_zone=os.environ.get("BLUESPIN_TARGET_ZONE", "kitchen").lower(),
            roc_source_port=int(os.environ.get("BLUESPIN_ROC_SOURCE_PORT", "10001")),
            roc_repair_port=int(os.environ.get("BLUESPIN_ROC_REPAIR_PORT", "10002")),
            roc_control_port=int(os.environ.get("BLUESPIN_ROC_CONTROL_PORT", "10003")),
            latency_preset=os.environ.get("BLUESPIN_LATENCY_PRESET", "auto").lower(),
            fec_mode=os.environ.get("BLUESPIN_FEC_MODE", "auto").lower(),
            pairing_window_s=int(os.environ.get("BLUESPIN_PAIRING_WINDOW_S", "120")),
            allow_device_connect=os.environ.get("BLUESPIN_ALLOW_CONNECT", "true").lower()
            in ("1", "true", "yes"),
            oled_enabled=os.environ.get("BLUESPIN_OLED_ENABLED", "false").lower()
            in ("1", "true", "yes"),
            oled_i2c_port=int(os.environ.get("BLUESPIN_OLED_I2C_PORT", "1")),
            oled_i2c_address=int(os.environ.get("BLUESPIN_OLED_I2C_ADDR", "0x3C"), 0),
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
    audio_level_pct: float = 0.0

    # ROC network transport state
    roc_target_zone: str = "kitchen"
    roc_target_zone_label: str = "Kitchen Media"
    roc_receiver_host: str = "192.168.1.17"
    roc_source_port: int = 10001
    roc_repair_port: int = 10002
    roc_control_port: int = 10003
    roc_latency_preset: str = "auto"
    roc_effective_latency_ms: int = 60
    roc_fec_mode: str = "auto"
    roc_fec_code: str = "rs8m"
    roc_sink_ready: bool = False
    roc_linked: bool = False
    roc_receiver_synced: bool = False
    roc_last_error: str = ""
    extra: dict[str, str] = field(default_factory=dict)
