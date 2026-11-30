"""Zone matrix loader and validation.

``zones.toml`` at the repository root is the single source of truth for the
receiver zones. The deploy drivers render receiver configuration and source
zone presets from it so the two Pis cannot disagree about names or ports.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
ZONES_PATH = ROOT_DIR / "zones.toml"

VALID_FEC = ("disable", "rs8m")


class ZoneError(ValueError):
    """Raised when zones.toml is missing or internally inconsistent."""


@dataclass(frozen=True, slots=True)
class Zone:
    id: str
    receiver_id: str
    label: str
    sendspin_name: str
    service: str
    port: int
    settings_dir: str
    audio_device: str
    alsa_card: int
    mixer: str
    hardware_label: str
    target_node: str
    manufacturer: str
    source_port: int
    repair_port: int
    control_port: int
    latency_ms: int
    fec: str


def _text(entry: dict[str, Any], key: str, where: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ZoneError(f"{where}: {key} must be a non-empty string")
    return value.strip()


def _int(entry: dict[str, Any], key: str, where: str, *, minimum: int, maximum: int) -> int:
    value = entry.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ZoneError(f"{where}: {key} must be an integer")
    if not minimum <= value <= maximum:
        raise ZoneError(f"{where}: {key} must be between {minimum} and {maximum}")
    return value


def _zone_from_entry(entry: dict[str, Any], index: int) -> Zone:
    where = f"zone[{index}]"
    roc = entry.get("roc")
    if not isinstance(roc, dict):
        raise ZoneError(f"{where}: [zone.roc] table is required")
    fec = _text(roc, "fec", f"{where}.roc")
    if fec not in VALID_FEC:
        raise ZoneError(f"{where}.roc: fec must be one of {list(VALID_FEC)}")
    return Zone(
        id=_text(entry, "id", where).lower(),
        receiver_id=_text(entry, "receiver_id", where).lower(),
        label=_text(entry, "label", where),
        sendspin_name=_text(entry, "sendspin_name", where),
        service=_text(entry, "service", where),
        port=_int(entry, "port", where, minimum=1, maximum=65535),
        settings_dir=_text(entry, "settings_dir", where),
        audio_device=_text(entry, "audio_device", where),
        alsa_card=_int(entry, "alsa_card", where, minimum=0, maximum=31),
        mixer=_text(entry, "mixer", where),
        hardware_label=_text(entry, "hardware_label", where),
        target_node=_text(entry, "target_node", where),
        manufacturer=_text(entry, "manufacturer", where),
        source_port=_int(roc, "source_port", f"{where}.roc", minimum=1, maximum=65535),
        repair_port=_int(roc, "repair_port", f"{where}.roc", minimum=1, maximum=65535),
        control_port=_int(roc, "control_port", f"{where}.roc", minimum=1, maximum=65535),
        latency_ms=_int(roc, "latency_ms", f"{where}.roc", minimum=10, maximum=500),
        fec=fec,
    )


def load_zones(path: Path = ZONES_PATH) -> list[Zone]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ZoneError(f"Cannot read {path}: {exc}") from exc
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ZoneError(f"{path} is not valid TOML: {exc}") from exc

    entries = data.get("zone")
    if not isinstance(entries, list) or not entries:
        raise ZoneError(f"{path} must define at least one [[zone]] table")

    zones = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ZoneError(f"zone[{index}] must be a table")
        zones.append(_zone_from_entry(entry, index))

    for field in ("id", "receiver_id", "service"):
        values = [getattr(zone, field) for zone in zones]
        duplicates = sorted({value for value in values if values.count(value) > 1})
        if duplicates:
            raise ZoneError(f"Duplicate {field}: {duplicates}")

    ports: dict[int, str] = {}
    for zone in zones:
        for label, port in (
            ("port", zone.port),
            ("source_port", zone.source_port),
            ("repair_port", zone.repair_port),
            ("control_port", zone.control_port),
        ):
            if port in ports:
                raise ZoneError(
                    f"Port {port} is used by both {ports[port]} and "
                    f"{zone.id}.{label}"
                )
            ports[port] = f"{zone.id}.{label}"
    return zones


def dashboard_payload(zones: list[Zone]) -> list[dict[str, Any]]:
    """Shape expected by receiver/dashboard_server.py."""
    return [
        {
            "id": zone.receiver_id,
            "roc_zone": zone.id,
            "service": zone.service,
            "conf": f"/etc/conf.d/{zone.service}",
            "log": f"/var/log/{zone.service}.log",
            "settings_dir": zone.settings_dir,
            "default_card": zone.alsa_card,
            "mixer": zone.mixer,
            "hardware_label": zone.hardware_label,
        }
        for zone in zones
    ]


def source_presets(zones: list[Zone]) -> dict[str, dict[str, Any]]:
    """Shape expected by source/bluespin_pi/config.py ZONE_PRESETS."""
    return {
        zone.id: {
            "label": zone.label,
            "source_port": zone.source_port,
            "repair_port": zone.repair_port,
            "control_port": zone.control_port,
        }
        for zone in zones
    }


def roc_defaults(zones: list[Zone]) -> dict[str, dict[str, Any]]:
    """Default /etc/roc-receivers.json, matching configure-roc-receivers."""
    return {
        zone.id: {
            "source_port": zone.source_port,
            "repair_port": zone.repair_port,
            "control_port": zone.control_port,
            "latency_ms": zone.latency_ms,
            "fec_code": zone.fec,
            "target_node": zone.target_node,
        }
        for zone in zones
    }
