"""Constants for the BlueSpin ROC integration."""

from __future__ import annotations

DOMAIN = "bluespin"

DEFAULT_PORT = 8080
DEFAULT_SCAN_INTERVAL = 5
MIN_SCAN_INTERVAL = 2
MAX_SCAN_INTERVAL = 60

CONF_HOST = "host"
CONF_PORT = "port"
CONF_NAME = "name"
CONF_SCAN_INTERVAL = "scan_interval"

MANUFACTURER = "BlueSpin"
MODEL = "ROC Source"

PLATFORMS: list[str] = [
    "binary_sensor",
    "button",
    "select",
    "sensor",
    "switch",
]

SERVICE_START_PAIRING = "start_pairing"
SERVICE_STOP_PAIRING = "stop_pairing"
SERVICE_RECONNECT = "reconnect"
SERVICE_DISCONNECT = "disconnect"
SERVICE_FORGET_ALL = "forget_all"
SERVICE_SET_ZONE = "set_zone"
SERVICE_SET_LATENCY = "set_latency"
SERVICE_SET_FEC = "set_fec"
SERVICE_ALLOW_CONNECT = "allow_connect"
