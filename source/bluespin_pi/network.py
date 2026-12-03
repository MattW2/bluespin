"""Describe the source Pi's uplink: Wi-Fi SSID/band/signal or Ethernet speed.

Kept out of ``config`` so the UI/probing code can be tested without a network
stack. Every probe fails soft: a missing ``nmcli``, an unnamed SSID or a
disconnected interface yields empty fields, never an exception.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import wifi_signal_dbm

logger = logging.getLogger(__name__)

NMCLI_TIMEOUT = 4.0
NMCLI_FIELDS = ("IN-USE", "SSID", "CHAN", "FREQ", "SIGNAL", "RATE")


@dataclass(slots=True)
class LinkInfo:
    """One snapshot of the outbound interface."""

    kind: str = "unknown"  # "wifi" | "ethernet" | "unknown"
    interface: str = ""
    ssid: str = ""
    band: str = ""  # "2.4 GHz" | "5 GHz" | "6 GHz"
    channel: int | None = None
    freq_mhz: int | None = None
    signal_dbm: int | None = None
    signal_pct: int | None = None
    link_mbps: int | None = None
    speed_mbps: int | None = None


def band_from_freq(freq_mhz: int | None) -> str:
    """Map a centre frequency to a human band label."""
    if not freq_mhz:
        return ""
    if 2400 <= freq_mhz < 2500:
        return "2.4 GHz"
    if 2500 <= freq_mhz < 5925:
        return "5 GHz"
    if 5925 <= freq_mhz <= 7125:
        return "6 GHz"
    return ""


def _split_escaped(line: str) -> list[str]:
    """Split nmcli -t output on unescaped colons (SSIDs may contain ':' as '\\:')."""
    fields: list[str] = []
    current: list[str] = []
    escaped = False
    for char in line:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(char)
    fields.append("".join(current))
    return fields


def _first_int(value: str) -> int | None:
    token = value.strip().split()[0] if value.strip() else ""
    return int(token) if token.isdigit() else None


def parse_nmcli_wifi(text: str) -> dict[str, object] | None:
    """Parse ``nmcli -t -f IN-USE,SSID,CHAN,FREQ,SIGNAL,RATE device wifi list``."""
    for line in text.splitlines():
        fields = _split_escaped(line)
        if len(fields) < len(NMCLI_FIELDS):
            continue
        in_use, ssid, chan, freq, signal, rate = fields[: len(NMCLI_FIELDS)]
        if in_use.strip() != "*":
            continue
        return {
            "ssid": ssid,
            "channel": _first_int(chan),
            "freq_mhz": _first_int(freq),
            "signal_pct": _first_int(signal),
            "link_mbps": _first_int(rate),
        }
    return None


def _run_nmcli(args: list[str]) -> str:
    try:
        result = subprocess.run(
            ["nmcli", *args],
            capture_output=True,
            text=True,
            timeout=NMCLI_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("nmcli unavailable: %s", exc)
        return ""
    if result.returncode != 0:
        logger.debug("nmcli exited %s: %s", result.returncode, result.stderr.strip())
        return ""
    return result.stdout


def _ethernet_speed(interface: str) -> int | None:
    try:
        raw = Path(f"/sys/class/net/{interface}/speed").read_text(
            encoding="utf-8", errors="replace"
        ).strip()
        return int(raw)
    except (OSError, ValueError):
        return None


def collect_link_info(interface: str, is_wifi: bool) -> LinkInfo:
    """Best-effort snapshot of the uplink used for ROC."""
    if not interface or interface == "unknown":
        return LinkInfo(kind="unknown", interface=interface or "")

    if not is_wifi:
        return LinkInfo(
            kind="ethernet",
            interface=interface,
            speed_mbps=_ethernet_speed(interface),
        )

    info = LinkInfo(kind="wifi", interface=interface)
    parsed = parse_nmcli_wifi(
        _run_nmcli(["-t", "-f", ",".join(NMCLI_FIELDS), "device", "wifi", "list"])
    )
    if parsed:
        info.ssid = str(parsed["ssid"])
        info.channel = parsed["channel"]  # type: ignore[assignment]
        info.freq_mhz = parsed["freq_mhz"]  # type: ignore[assignment]
        info.signal_pct = parsed["signal_pct"]  # type: ignore[assignment]
        info.link_mbps = parsed["link_mbps"]  # type: ignore[assignment]
    info.band = band_from_freq(info.freq_mhz)
    info.signal_dbm = wifi_signal_dbm(interface)
    return info
