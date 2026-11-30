#!/usr/bin/env python3
"""Lightweight web dashboard for the Raspberry Pi Sendspin dual-zone audio receiver."""

import glob
import importlib.metadata
import json
import logging
import os
import re
import shlex
import socket
import struct
import subprocess
import threading
import time
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    import fcntl
except ImportError:  # non-Linux dev box / CI: only get_iface_ipv4 needs it
    fcntl = None

APP_VERSION = "1.1.2"
logger = logging.getLogger("pi-dashboard")


def _dashboard_template_candidates():
    override = os.environ.get("DASHBOARD_TEMPLATE")
    if override:
        yield Path(override)
    yield Path("/usr/share/pi-dashboard/dashboard.html")
    yield Path(__file__).resolve().parent / "templates" / "dashboard.html"


def load_dashboard_page():
    """Load the dashboard HTML from the deployed share dir or the repo tree."""
    checked = []
    for path in _dashboard_template_candidates():
        checked.append(str(path))
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise RuntimeError(f"Cannot read dashboard template {path}: {exc}") from exc
    raise RuntimeError("Dashboard template not found; looked in: " + ", ".join(checked))


DASHBOARD_ZONES_PATH = "/etc/pi-dashboard-zones.json"

# Fallback used on developer machines and before the first receiver deploy.
# `fleet deploy receiver` writes DASHBOARD_ZONES_PATH from zones.toml, and the
# zone consistency test keeps this list in sync with that file.
DEFAULT_ZONES = [
    {
        "id": "boss",
        "roc_zone": "kitchen",
        "service": "sendspin.boss",
        "conf": "/etc/conf.d/sendspin.boss",
        "log": "/var/log/sendspin.boss.log",
        "settings_dir": "/etc/sendspin/boss",
        "default_card": 0,
        "mixer": "Digital",
        "hardware_label": "Allo Boss DAC (I2S)",
    },
    {
        "id": "usb",
        "roc_zone": "deck",
        "service": "sendspin.usb",
        "conf": "/etc/conf.d/sendspin.usb",
        "log": "/var/log/sendspin.usb.log",
        "settings_dir": "/etc/sendspin/usb",
        "default_card": 1,
        "mixer": "Headphone",
        "hardware_label": "Apple USB-C 3.5mm DAC",
    },
]


def _load_dashboard_zones():
    """Load the deployed zone list, falling back to DEFAULT_ZONES."""
    raw = os.environ.get("DASHBOARD_ZONES", "").strip()
    path = Path(os.environ.get("DASHBOARD_ZONES_FILE", DASHBOARD_ZONES_PATH))
    if raw:
        source = "DASHBOARD_ZONES"
    else:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return [dict(zone) for zone in DEFAULT_ZONES]
        except OSError as exc:
            logger.warning("Cannot read %s: %s; using built-in zones", path, exc)
            return [dict(zone) for zone in DEFAULT_ZONES]
        source = str(path)

    try:
        zones = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("Invalid %s: %s; using built-in zones", source, exc)
        return [dict(zone) for zone in DEFAULT_ZONES]
    required = {"id", "roc_zone", "service", "conf", "log"}
    if (
        not isinstance(zones, list)
        or not zones
        or any(not isinstance(zone, dict) or not required <= zone.keys() for zone in zones)
    ):
        logger.warning("Invalid %s: expected a non-empty list of zone objects", source)
        return [dict(zone) for zone in DEFAULT_ZONES]
    return zones


ZONES = _load_dashboard_zones()
ROC_ZONES = tuple(zone.get("roc_zone") or zone["id"] for zone in ZONES)

AUX_SERVICES = [
    {"service": "pipewire-system", "label": "PipeWire Audio Mixer", "log": "/var/log/pipewire-system.log"},
    {"service": "wireplumber-system", "label": "WirePlumber Policy Manager", "log": "/var/log/wireplumber-system.log"},
    {"service": "roc-receivers", "label": "ROC Network Audio Receivers", "log": "/var/log/roc-receivers.log"},
    {"service": "monitor-usb-dac", "label": "USB DAC Hotplug Monitor", "log": "/var/log/monitor-usb-dac.log"},
    {"service": "beszel-agent", "label": "Beszel Monitoring Agent", "log": "/var/log/beszel-agent.log"},
    {"service": "sshd", "label": "OpenSSH Server", "log": None},
    {"service": "ntpd", "label": "NTP Time Sync", "log": None},
    {"service": "avahi-daemon", "label": "Avahi mDNS (.local)", "log": None},
    {"service": "pi-dashboard", "label": "Pi Status Dashboard", "log": "/var/log/pi-dashboard.log"},
]

ALLOWED_RESTARTS = {zone["service"] for zone in ZONES} | {
    "pipewire-system",
    "wireplumber-system",
    "roc-receivers",
    "monitor-usb-dac",
    "beszel-agent",
}

# ROC zone names are the keys of /etc/roc-receivers.json and must match the
# zone presets the source Pi sends. ldpc is not built into the roc-* tools here.
VALID_ROC_FEC = ("disable", "rs8m")
ROC_CONFIG_PATH = "/etc/roc-receivers.json"
# lbu writes its archive through $TMPDIR; the tmpfs root is only 650 MB.
LBU_COMMAND = ["env", "TMPDIR=/dev/shm", "lbu", "commit", "-d"]
# Measured: 68 s on a Pi 3B SD card for a ~37 MB apkovl; leave real headroom so
# a slow commit is not reported as a failure while it is still writing.
LBU_TIMEOUT = 300

LBU_WATCH_PATHS = [
    *[
        f"{zone['settings_dir']}/{name}"
        for zone in ZONES
        if zone.get("settings_dir")
        for name in ("identity-daemon.json", "pairing-store-daemon.json")
    ],
    *[f"/etc/conf.d/{zone['service']}" for zone in ZONES],
    "/etc/conf.d/beszel-agent",
    "/etc/conf.d/pi-dashboard",
    "/etc/asound.conf",
    "/etc/roc-receivers.json",
    "/etc/pi-dashboard-zones.json",
    "/etc/pipewire/roc-receivers.conf",
    "/etc/init.d/pipewire-system",
    "/etc/init.d/wireplumber-system",
    "/etc/init.d/roc-receivers",
    "/etc/init.d/sendspin",
    "/etc/init.d/monitor-usb-dac",
    "/etc/init.d/beszel-agent",
    "/etc/init.d/pi-dashboard",
    "/usr/bin/configure-roc-receivers",
    "/usr/bin/monitor-usb-dac",
    "/usr/bin/pi-dashboard",
    "/var/lib/beszel-agent/fingerprint",
]

_METRICS_LOCK = threading.Lock()
_PREV_CPU = None
_PREV_NET = {}
# One lock per action class: a 20-second `rc-service restart` must not block an
# LBU commit or a ROC config change, but two restarts of the same service must
# not race each other.
_LBU_LOCK = threading.Lock()
_ROC_LOCK = threading.Lock()
_MIXER_LOCK = threading.Lock()
_STATUS_LOCK = threading.Lock()
_STATUS_CACHE = {"payload": None, "collected": 0.0}
_SERVICE_LOCKS = {}
_SERVICE_LOCKS_GUARD = threading.Lock()


def service_lock(service_name):
    with _SERVICE_LOCKS_GUARD:
        lock = _SERVICE_LOCKS.get(service_name)
        if lock is None:
            lock = threading.Lock()
            _SERVICE_LOCKS[service_name] = lock
        return lock

try:
    SENDSPIN_VERSION = importlib.metadata.version("sendspin")
except Exception:
    SENDSPIN_VERSION = "unknown"

try:
    AIOSENDSPIN_VERSION = importlib.metadata.version("aiosendspin")
except Exception:
    AIOSENDSPIN_VERSION = "unknown"


def read_text(path, default=""):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return default


def tail_lines(path, count=120, max_bytes=256 * 1024):
    """Return at most `count` trailing lines, reading only the last `max_bytes`.

    The receiver logs live on a tmpfs root, so an unbounded read of a runaway
    log both burns RAM and stalls every /api/status poll.
    """
    try:
        with open(path, "rb") as fh:
            try:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - max_bytes))
                if size > max_bytes:
                    fh.readline()  # skip the truncated first line
            except OSError:
                fh.seek(0)
            data = fh.read()
    except OSError:
        return []
    return data.decode("utf-8", "replace").splitlines()[-count:]


def write_json_atomic(path, payload, backup=True):
    """Replace a JSON file in one step so a crash cannot leave it half-written."""
    directory = os.path.dirname(path) or "."
    tmp_path = os.path.join(directory, f".{os.path.basename(path)}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    if backup and os.path.exists(path):
        try:
            backup_path = path + ".bak"
            with open(path, "rb") as src, open(backup_path, "wb") as dst:
                dst.write(src.read())
        except OSError:
            pass
    os.replace(tmp_path, path)


def run_cmd(cmd, timeout=5):
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def scan_processes():
    """Single pass over /proc to avoid repeated process scans or subprocess forks."""
    procs = []
    now = time.time()
    for pid_dir in glob.glob("/proc/[0-9]*"):
        pid_str = os.path.basename(pid_dir)
        if not pid_str.isdigit():
            continue
        cmdline_raw = read_text(os.path.join(pid_dir, "cmdline"))
        if not cmdline_raw:
            continue
        args = [a for a in cmdline_raw.split("\x00") if a]
        if not args:
            continue
        procs.append({
            "pid": int(pid_str),
            "pid_dir": pid_dir,
            "args": args,
            "cmd_str": " ".join(args),
            "now": now,
        })
    return procs


def enrich_process_metrics(proc_entry):
    pid_dir = proc_entry["pid_dir"]
    rss_kb = 0
    for line in read_text(os.path.join(pid_dir, "status")).splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                rss_kb = int(parts[1])
            break
    proc_uptime_sec = None
    try:
        st = os.stat(pid_dir)
        proc_uptime_sec = max(0, int(proc_entry["now"] - st.st_mtime))
    except OSError:
        pass
    return {
        "pid": proc_entry["pid"],
        "rss_mb": round(rss_kb / 1024.0, 1),
        "uptime_seconds": proc_uptime_sec,
    }


def get_service_status_fast(service_name, procs=None):
    """Fast OpenRC status check using /run/openrc state with fallback to rc-service."""
    if os.path.isdir("/run/openrc"):
        started_path = f"/run/openrc/started/{service_name}"
        if os.path.exists(started_path) or os.path.islink(started_path):
            return "started"
        failed_path = f"/run/openrc/failed/{service_name}"
        if os.path.exists(failed_path):
            return "crashed"
        return "stopped"

    rc, out, err = run_cmd(["rc-service", service_name, "status"], timeout=3)
    text = f"{out} {err}".lower()
    if "status: started" in text:
        return "started"
    if "status: crashed" in text:
        return "crashed"
    if "status: stopped" in text:
        return "stopped"
    if rc == 0:
        return "started"
    return "unknown"


def get_cpu_metrics():
    global _PREV_CPU
    stat_text = read_text("/proc/stat")
    cpu_pct = None
    for line in stat_text.splitlines():
        if line.startswith("cpu "):
            parts = [int(x) for x in line.split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            total = sum(parts)
            with _METRICS_LOCK:
                if _PREV_CPU is not None:
                    d_total = total - _PREV_CPU[0]
                    d_idle = idle - _PREV_CPU[1]
                    if d_total > 0:
                        cpu_pct = round((1.0 - (d_idle / d_total)) * 100.0, 1)
                _PREV_CPU = (total, idle)
            break

    load_raw = read_text("/proc/loadavg").split()
    load_avg = load_raw[:3] if len(load_raw) >= 3 else ["0", "0", "0"]

    freq_raw = read_text("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq").strip()
    freq_mhz = round(int(freq_raw) / 1000.0) if freq_raw.isdigit() else None

    return {
        "usage_pct": cpu_pct,
        "cores": os.cpu_count() or 4,
        "load_1m": float(load_avg[0]),
        "load_5m": float(load_avg[1]),
        "load_15m": float(load_avg[2]),
        "freq_mhz": freq_mhz,
    }


def get_thermal_and_power():
    temp_c = None
    for path in ("/sys/class/hwmon/hwmon0/temp1_input", "/sys/class/thermal/thermal_zone0/temp"):
        raw = read_text(path).strip()
        if raw.lstrip("-").isdigit():
            temp_c = round(int(raw) / 1000.0, 1)
            break

    undervoltage_alarm = None
    for hwmon in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        if read_text(os.path.join(hwmon, "name")).strip() == "rpi_volt":
            alarm_raw = read_text(os.path.join(hwmon, "in0_lcrit_alarm")).strip()
            if alarm_raw in ("0", "1"):
                undervoltage_alarm = alarm_raw == "1"
            break

    return {
        "temp_c": temp_c,
        "undervoltage": undervoltage_alarm,
    }


def get_memory_metrics():
    meminfo = {}
    for line in read_text("/proc/meminfo").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            num = v.strip().split()[0]
            if num.isdigit():
                meminfo[k] = int(num)  # kB

    total_kb = meminfo.get("MemTotal", 0)
    avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
    free_kb = meminfo.get("MemFree", 0)
    buffers_kb = meminfo.get("Buffers", 0) + meminfo.get("Cached", 0) + meminfo.get("SReclaimable", 0)
    used_kb = max(0, total_kb - avail_kb)
    swap_total_kb = meminfo.get("SwapTotal", 0)
    swap_free_kb = meminfo.get("SwapFree", 0)

    return {
        "total_mb": round(total_kb / 1024.0, 1),
        "used_mb": round(used_kb / 1024.0, 1),
        "available_mb": round(avail_kb / 1024.0, 1),
        "free_mb": round(free_kb / 1024.0, 1),
        "cache_mb": round(buffers_kb / 1024.0, 1),
        "used_pct": round((used_kb / total_kb) * 100.0, 1) if total_kb else 0.0,
        "swap_total_mb": round(swap_total_kb / 1024.0, 1),
        "swap_used_mb": round((swap_total_kb - swap_free_kb) / 1024.0, 1),
    }


def get_storage_metrics():
    def stat_mount(path):
        try:
            st = os.statvfs(path)
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            used = total - (st.f_bfree * st.f_frsize)
            pct = round((used / total) * 100.0, 1) if total else 0.0
            return {
                "path": path,
                "total_mb": round(total / (1024 * 1024), 1),
                "used_mb": round(used / (1024 * 1024), 1),
                "free_mb": round(free / (1024 * 1024), 1),
                "used_pct": pct,
            }
        except OSError:
            return None

    apkovl_info = None
    uncommitted_files = []
    apkovls = sorted(glob.glob("/media/mmcblk0p1/*.apkovl.tar.gz"))
    if apkovls:
        p = apkovls[0]
        try:
            st = os.stat(p)
            apkovl_mtime = st.st_mtime
            for watch_path in LBU_WATCH_PATHS:
                try:
                    wst = os.stat(watch_path)
                    if wst.st_mtime > apkovl_mtime + 2.0:
                        uncommitted_files.append(watch_path)
                except OSError:
                    pass
            apkovl_info = {
                "filename": os.path.basename(p),
                "size_mb": round(st.st_size / (1024 * 1024), 2),
                "modified_at": datetime.fromtimestamp(apkovl_mtime, tz=UTC).isoformat(),
                "uncommitted_files": uncommitted_files,
            }
        except OSError:
            pass

    return {
        "ram_root": stat_mount("/"),
        "sd_boot": stat_mount("/media/mmcblk0p1"),
        "apkovl": apkovl_info,
    }


def get_iface_ipv4(iface):
    """Pure-Python SIOCGIFADDR lookup without spawning `ip` subprocess."""
    if fcntl is None:
        return []
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(
            s.fileno(),
            0x8915,  # SIOCGIFADDR
            struct.pack("256s", iface[:15].encode("utf-8")),
        )
        return [socket.inet_ntoa(packed[20:24])]
    except OSError:
        return []
    finally:
        s.close()


def get_network_metrics():
    global _PREV_NET
    now = time.monotonic()

    interfaces = []
    for line in read_text("/proc/net/dev").splitlines()[2:]:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        iface = iface.strip()
        if iface == "lo":
            continue
        cols = rest.split()
        if len(cols) < 10:
            continue
        rx_bytes = int(cols[0])
        tx_bytes = int(cols[8])
        state = read_text(f"/sys/class/net/{iface}/operstate").strip() or "unknown"
        speed_raw = read_text(f"/sys/class/net/{iface}/speed").strip()
        speed_mbps = int(speed_raw) if speed_raw.lstrip("-").isdigit() and int(speed_raw) > 0 else None

        rx_bps = None
        tx_bps = None
        with _METRICS_LOCK:
            prev = _PREV_NET.get(iface)
            if prev is not None:
                dt = now - prev[0]
                if dt > 0.1:
                    rx_bps = max(0.0, round((rx_bytes - prev[1]) / dt, 1))
                    tx_bps = max(0.0, round((tx_bytes - prev[2]) / dt, 1))
            _PREV_NET[iface] = (now, rx_bytes, tx_bytes)

        interfaces.append({
            "name": iface,
            "state": state,
            "ips": get_iface_ipv4(iface),
            "speed_mbps": speed_mbps,
            "rx_mb": round(rx_bytes / (1024 * 1024), 2),
            "tx_mb": round(tx_bytes / (1024 * 1024), 2),
            "rx_bps": rx_bps,
            "tx_bps": tx_bps,
        })

    return interfaces


def get_system_info():
    uptime_raw = read_text("/proc/uptime").split()
    uptime_sec = int(float(uptime_raw[0])) if uptime_raw else 0
    return {
        "hostname": socket.gethostname(),
        "alpine_release": read_text("/etc/alpine-release").strip() or "unknown",
        "kernel": os.uname().release,
        "arch": os.uname().machine,
        "uptime_seconds": uptime_sec,
        "server_time": datetime.now(UTC).isoformat(timespec="seconds"),
        "sendspin_version": SENDSPIN_VERSION,
        "aiosendspin_version": AIOSENDSPIN_VERSION,
        "dashboard_version": APP_VERSION,
    }


def parse_conf_file(path):
    data = {}
    for line in read_text(path).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def parse_sendspin_args(args_str):
    parsed = {}
    try:
        tokens = shlex.split(args_str)
    except ValueError:
        tokens = args_str.split()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--") and i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
            parsed[tok[2:]] = tokens[i + 1]
            i += 2
        else:
            i += 1
    return parsed


def find_process_by_settings_dir(settings_dir, service_name, procs):
    if not settings_dir:
        return None
    for p in procs:
        # Match actual python3 sendspin process (not supervise-daemon wrapper)
        if "supervise-daemon" in p["args"][0]:
            continue
        if "sendspin" in p["cmd_str"] and settings_dir in p["args"]:
            info = enrich_process_metrics(p)
            info["service"] = service_name
            return info
    return None


def get_alsa_cards():
    cards = {}
    raw = read_text("/proc/asound/cards")
    for line in raw.splitlines():
        m = re.match(r"^\s*(\d+)\s+\[([^\]]+)\]:\s*(.+)$", line)
        if m:
            idx = int(m.group(1))
            cards[idx] = {
                "index": idx,
                "short_name": m.group(2).strip(),
                "description": m.group(3).strip(),
            }
    return cards


def _first_playback_pcm(card_dir):
    """First playback stream directory of a card (some DACs expose pcm2p first)."""
    try:
        names = sorted(os.listdir(card_dir))
    except OSError:
        return None
    for name in names:
        m = re.match(r"^pcm(\d+)p$", name)
        if m and os.path.isdir(os.path.join(card_dir, name, "sub0")):
            return name
    return None


def get_alsa_playback_state(card_idx):
    card_dir = f"/proc/asound/card{card_idx}"
    if not os.path.isdir(card_dir):
        return {"present": False, "state": "disconnected", "hw_params": None, "pcm": None}

    pcm = _first_playback_pcm(card_dir) or "pcm0p"
    status_text = read_text(os.path.join(card_dir, pcm, "sub0/status")).strip()
    hw_text = read_text(os.path.join(card_dir, pcm, "sub0/hw_params")).strip()

    state = "idle"
    if "state: RUNNING" in status_text:
        state = "playing"
    elif "state: PREPARED" in status_text or "state: DRAINING" in status_text:
        state = "active"
    elif status_text and status_text != "closed":
        state = status_text.splitlines()[0].replace("state:", "").strip().lower()

    hw_info = {}
    if hw_text and hw_text != "closed":
        for line in hw_text.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                hw_info[k.strip()] = v.strip()

    return {"present": True, "state": state, "hw_params": hw_info or None, "pcm": pcm}


def get_mixer_volume(card_idx, control_name):
    if not os.path.isdir(f"/proc/asound/card{card_idx}"):
        return None
    rc, out, _ = run_cmd(["amixer", "-c", str(card_idx), "sget", control_name], timeout=2)
    if rc != 0 or not out:
        return None
    pct_match = re.search(r"\[(\d+)%\]", out)
    db_match = re.search(r"\[([-\d.]+dB)\]", out)
    mute_match = re.search(r"\[(on|off)\]", out)
    return {
        "control": control_name,
        "percent": int(pct_match.group(1)) if pct_match else None,
        "db": db_match.group(1) if db_match else None,
        "muted": (mute_match.group(1) == "off") if mute_match else False,
    }


def zone_config(zone):
    """Current effective per-zone settings from /etc/conf.d/<service>."""
    conf = parse_conf_file(zone["conf"])
    args = parse_sendspin_args(conf.get("SENDSPIN_ARGS", ""))
    raw_dev = args.get("audio-device", "")
    return {
        "name": conf.get("SENDSPIN_NAME", zone["service"]),
        "card": int(raw_dev) if raw_dev.isdigit() else zone["default_card"],
        "mixer": conf.get("SENDSPIN_MIXER", zone["mixer"]),
        "port": int(args["port"]) if args.get("port", "").isdigit() else None,
        "settings_dir": args.get("settings-dir"),
    }


def set_zone_volume(zone_id, percent=None, muted=None):
    """Write a zone's hardware mixer. Returns (ok, message, state)."""
    zone = next((z for z in ZONES if z["id"] == zone_id), None)
    if zone is None:
        choices = ", ".join(z["id"] for z in ZONES)
        return False, f"Unknown zone {zone_id!r}; choose one of {choices}", None

    effective = zone_config(zone)
    card, control = effective["card"], effective["mixer"]
    if not os.path.isdir(f"/proc/asound/card{card}"):
        return False, f"Sound card {card} ({zone['hardware_label']}) is not present", None

    commands = []
    if percent is not None:
        commands.append(["amixer", "-q", "-c", str(card), "sset", control, f"{percent}%"])
    if muted is not None:
        commands.append(["amixer", "-q", "-c", str(card), "sset", control, "mute" if muted else "unmute"])
    if not commands:
        return False, "Nothing to change: send percent and/or muted", None

    for cmd in commands:
        rc, out, err = run_cmd(cmd, timeout=5)
        if rc != 0:
            return False, f"{cmd[0]} {control} failed: {err or out}", None
    return True, f"Set {control} on card {card}", get_mixer_volume(card, control)


def parse_sendspin_log(log_path, has_paired_records=False, tail=400, recent_count=25):
    lines = tail_lines(log_path, count=tail)
    recent = lines[-recent_count:] if lines else []

    latest_daemon_idx = 0
    for idx, line in enumerate(lines):
        if "Starting Sendspin daemon:" in line:
            latest_daemon_idx = idx

    current_run_lines = lines[latest_daemon_idx:] if lines else []

    client_id = None
    admitted_server = None
    audio_format = None
    server_delay = None
    stream_state = "idle"
    latest_pairing_code = None
    pairing_code_active = False
    last_volume_pct = None

    for line in current_run_lines:
        m = re.search(r"Starting Sendspin daemon:\s+(\S+)", line)
        if m:
            client_id = m.group(1)
        m = re.search(r"Admitted server '([^']+)'", line)
        if m:
            admitted_server = m.group(1)
            pairing_code_active = False
        if "Handshake with server complete" in line:
            pairing_code_active = False
        if "Server disconnected" in line:
            admitted_server = None
            stream_state = "idle"
        m = re.search(r"Audio format:\s+(.+)$", line)
        if m:
            audio_format = m.group(1).strip()
        m = re.search(r"Server set delay:\s+(.+)$", line)
        if m:
            server_delay = m.group(1).strip()
        if "Stream STARTED" in line:
            stream_state = "streaming"
        elif "Stream stopped" in line or "Stream STOPPED" in line:
            stream_state = "idle"
        m = re.search(r"Server set player volume:\s+(\d+)%", line)
        if m:
            last_volume_pct = int(m.group(1))
        m = re.search(r"enter pairing code\s+([0-9-]+)\s+on the server", line, re.IGNORECASE)
        if m:
            latest_pairing_code = m.group(1)
            pairing_code_active = True

    # Fallback: search the tail window for the last historical pairing code
    # (the daemon may have restarted before the window we keep).
    if latest_pairing_code is None:
        for line in lines:
            m = re.search(r"enter pairing code\s+([0-9-]+)\s+on the server", line, re.IGNORECASE)
            if m:
                latest_pairing_code = m.group(1)
                pairing_code_active = False

    if has_paired_records and admitted_server:
        pairing_code_active = False

    return {
        "client_id": client_id,
        "admitted_server": admitted_server,
        "audio_format": audio_format,
        "server_delay": server_delay,
        "stream_state": stream_state,
        "last_volume_pct": last_volume_pct,
        "latest_pairing_code": latest_pairing_code,
        "pairing_code_active": pairing_code_active,
        "recent_lines": recent,
    }


def read_pairing_store(settings_dir):
    if not settings_dir:
        return None
    store_path = os.path.join(settings_dir, "pairing-store-daemon.json")
    raw = read_text(store_path)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None

    records = []
    for rec_id, rec in (data.get("records") or {}).items():
        if not isinstance(rec, dict):
            continue
        records.append({
            "record_id": rec_id,
            "server_id": rec.get("server_id"),
            "used": rec.get("used"),
            "created_at": rec.get("created_at"),
            "last_used_at": rec.get("last_used_at"),
        })
    records.sort(key=lambda r: r.get("last_used_at") or r.get("created_at") or "", reverse=True)

    return {
        "pairing_config": data.get("pairing_config") or {},
        "last_playback_server_id": data.get("last_playback_server_id"),
        "pin_failures": data.get("pin_failures", 0),
        "records": records,
    }


def get_zones_status(procs):
    cards = get_alsa_cards()
    zones_out = []

    for zone in ZONES:
        conf = parse_conf_file(zone["conf"])
        effective = zone_config(zone)
        name = effective["name"]
        manufacturer = conf.get("SENDSPIN_MANUFACTURER")
        port = effective["port"]
        card_idx = effective["card"]
        settings_dir = effective["settings_dir"]

        svc_status = get_service_status_fast(zone["service"], procs)
        proc = find_process_by_settings_dir(settings_dir, zone["service"], procs)
        alsa = get_alsa_playback_state(card_idx)
        mixer = get_mixer_volume(card_idx, zone["mixer"])
        pairing_store = read_pairing_store(settings_dir)
        has_paired = bool(pairing_store and pairing_store.get("records"))
        log_info = parse_sendspin_log(zone["log"], has_paired_records=has_paired)

        zones_out.append({
            "id": zone["id"],
            "service": zone["service"],
            "name": name,
            "manufacturer": manufacturer,
            "hardware_label": zone["hardware_label"],
            "service_status": svc_status,
            "port": port,
            "audio_device": card_idx,
            "card_info": cards.get(card_idx),
            "settings_dir": settings_dir,
            "process": proc,
            "alsa": alsa,
            "mixer": mixer,
            "client_id": log_info["client_id"],
            "admitted_server": log_info["admitted_server"],
            "audio_format": log_info["audio_format"],
            "server_delay": log_info["server_delay"],
            "stream_state": log_info["stream_state"],
            "last_volume_pct": log_info["last_volume_pct"],
            "latest_pairing_code": log_info["latest_pairing_code"],
            "pairing_code_active": log_info["pairing_code_active"],
            "pairing_store": pairing_store,
            "log_path": zone["log"],
            "recent_logs": log_info["recent_lines"],
        })

    return zones_out


def detect_service_warning(service_name, recent_logs):
    if not recent_logs:
        return None
    tail = "\n".join(recent_logs[-8:])
    if service_name == "beszel-agent":
        if "fingerprint mismatch" in tail:
            return "fingerprint mismatch"
        if "WARN Disconnected from hub" in tail and "INFO" not in recent_logs[-1]:
            return "hub disconnected"
    return None


def get_aux_services_status(procs):
    out = []
    for svc in AUX_SERVICES:
        status = get_service_status_fast(svc["service"], procs)
        logs = []
        if svc["log"]:
            logs = tail_lines(svc["log"], count=25)
        warning = detect_service_warning(svc["service"], logs)
        out.append({
            "service": svc["service"],
            "label": svc["label"],
            "status": status,
            "warning": warning,
            "restartable": svc["service"] in ALLOWED_RESTARTS,
            "log_path": svc["log"],
            "recent_logs": logs,
        })
    return out


def get_roc_status():
    cfg_raw = read_text(ROC_CONFIG_PATH)
    zones = {}
    config_error = None
    if cfg_raw:
        try:
            zones = json.loads(cfg_raw)
            if not isinstance(zones, dict):
                config_error = f"{ROC_CONFIG_PATH} is not a JSON object"
                zones = {}
        except json.JSONDecodeError as exc:
            config_error = f"{ROC_CONFIG_PATH} is invalid: {exc}"
    return {
        "service_status": get_service_status_fast("roc-receivers"),
        "zones": zones,
        "configured_zones": [z for z in ROC_ZONES if isinstance(zones.get(z), dict)],
        "unknown_zones": sorted(k for k in zones if k not in ROC_ZONES),
        "allowed_zones": list(ROC_ZONES),
        "config_error": config_error,
        "valid_fec_codes": list(VALID_ROC_FEC),
    }


def log_source_path(service):
    """Resolve a whitelisted service name to its log path (never a caller path)."""
    for zone in ZONES:
        if zone["service"] == service:
            return zone["log"]
    for svc in AUX_SERVICES:
        if svc["service"] == service and svc["log"]:
            return svc["log"]
    return None


def validate_roc_payload(payload):
    """Validate a ROC config POST. Returns (zone, latency_ms, fec_code, error)."""
    if not isinstance(payload, dict):
        return None, None, None, "Body must be a JSON object"

    zone = str(payload.get("zone") or "").lower().strip()
    if zone and zone not in ROC_ZONES:
        return None, None, None, f"Unknown zone {zone!r}; choose one of {list(ROC_ZONES)}"

    latency_ms = None
    if payload.get("latency_ms") is not None:
        try:
            latency_ms = int(payload["latency_ms"])
        except (TypeError, ValueError):
            return None, None, None, "latency_ms must be an integer"
        if not 10 <= latency_ms <= 500:
            return None, None, None, "latency_ms must be between 10 and 500"

    fec_code = None
    if payload.get("fec_code") is not None:
        fec_code = str(payload["fec_code"]).lower().strip()
        if fec_code not in VALID_ROC_FEC:
            return None, None, None, f"fec_code {fec_code!r} must be one of {list(VALID_ROC_FEC)}"

    if latency_ms is None and fec_code is None:
        return None, None, None, "Nothing to change: send latency_ms and/or fec_code"

    return (zone or None), latency_ms, fec_code, None


def apply_roc_config(zone, latency_ms, fec_code):
    """Write per-zone ROC settings and reload the receivers.

    Returns (ok, message, config). Restarting `roc-receivers` drops audio in
    *both* zones, so an unchanged request is a successful no-op.
    """
    cfg_path = ROC_CONFIG_PATH
    try:
        with open(cfg_path, "rb") as f:
            original_raw = f.read()
        cfg = json.loads(original_raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        return False, f"{cfg_path} is not valid JSON: {exc}", {}
    except OSError as exc:
        return False, f"Could not read {cfg_path}: {exc}", {}

    if not isinstance(cfg, dict):
        return False, f"{cfg_path} must contain a JSON object", {}

    targets = [zone] if zone else [z for z in ROC_ZONES if z in cfg]
    changed = []
    for z in targets:
        entry = cfg.get(z)
        if not isinstance(entry, dict):
            continue
        touched = False
        if latency_ms is not None and entry.get("latency_ms") != latency_ms:
            entry["latency_ms"] = latency_ms
            touched = True
        if fec_code is not None and entry.get("fec_code") != fec_code:
            entry["fec_code"] = fec_code
            touched = True
        if touched:
            changed.append(z)

    if not changed:
        if targets:
            return True, f"ROC config for {', '.join(targets)} already matches; nothing restarted", cfg
        return False, f"{cfg_path} has no writable zone entries ({'/ '.join(ROC_ZONES)})", cfg

    try:
        write_json_atomic(cfg_path, cfg)
    except OSError as exc:
        return False, f"Could not write {cfg_path}: {exc}", cfg

    rc1, out1, err1 = run_cmd(["/usr/bin/configure-roc-receivers"], timeout=10)
    if rc1 == 0:
        rc2, out2, err2 = run_cmd(["rc-service", "roc-receivers", "restart"], timeout=15)
        if rc2 == 0:
            return (
                True,
                f"Updated ROC config for {', '.join(changed)} - "
                "Commit LBU to keep it after reboot",
                cfg,
            )
        failure = f"roc-receivers restart failed: {err2 or out2}"
    else:
        failure = f"configure-roc-receivers failed: {err1 or out1}"

    # Roll back so the on-disk config still matches the receivers that are
    # (partly) running, then best-effort reload the previous state.
    try:
        tmp_path = cfg_path + ".rollback"
        with open(tmp_path, "wb") as f:
            f.write(original_raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, cfg_path)
        run_cmd(["/usr/bin/configure-roc-receivers"], timeout=10)
        run_cmd(["rc-service", "roc-receivers", "restart"], timeout=15)
        rolled_back = "previous config restored"
    except OSError as exc:
        rolled_back = f"ROLLBACK FAILED ({exc}) - check {cfg_path}.bak"
    return False, f"{failure}; {rolled_back}", cfg


def invalidate_status_cache():
    """Drop the cached snapshot so the next poll reflects a completed action."""
    with _STATUS_LOCK:
        _STATUS_CACHE["payload"] = None
        _STATUS_CACHE["collected"] = 0.0


def collect_full_status(max_age_s=1.5):
    """Build one status snapshot; concurrent pollers share it (single-flight).

    Without this, N dashboard tabs plus the HA sensor each trigger a full
    /proc scan and each corrupt the others' CPU/net delta windows.
    """
    now = time.monotonic()
    with _STATUS_LOCK:
        if _STATUS_CACHE["payload"] is not None and now - _STATUS_CACHE["collected"] < max_age_s:
            return _STATUS_CACHE["payload"]
        procs = scan_processes()
        payload = {
            "system": get_system_info(),
            "cpu": get_cpu_metrics(),
            "thermal": get_thermal_and_power(),
            "memory": get_memory_metrics(),
            "storage": get_storage_metrics(),
            "network": get_network_metrics(),
            "zones": get_zones_status(procs),
            "roc": get_roc_status(),
            "services": get_aux_services_status(procs),
            "alsa_cards": list(get_alsa_cards().values()),
        }
        _STATUS_CACHE["payload"] = payload
        _STATUS_CACHE["collected"] = now
        return payload


HTML_PAGE = load_dashboard_page()


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = f"PiSendspinDashboard/{APP_VERSION}"

    def log_message(self, fmt, *args):
        # Skip routine polling requests to prevent /var/log/pi-dashboard.log from bloating RAM tmpfs
        if self.command == "GET" and self.path.startswith(("/api/status", "/api/health")):
            return
        print(f"{self.address_string()} - {fmt % args}", flush=True)

    def send_json(self, payload, status=HTTPStatus.OK):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/status":
            self.send_json(collect_full_status())
        elif path == "/api/roc/status":
            self.send_json(get_roc_status())
        elif path == "/api/logs":
            self.handle_logs(parsed.query)
        elif path == "/api/health":
            self.send_json({"ok": True, "version": APP_VERSION})
        else:
            self.send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def handle_logs(self, query):
        params = parse_qs(query or "")
        service = (params.get("service") or [""])[0]
        log_path = log_source_path(service)
        if log_path is None:
            choices = sorted(
                [z["service"] for z in ZONES] + [s["service"] for s in AUX_SERVICES if s["log"]]
            )
            self.send_json(
                {
                    "ok": False,
                    "error": f"Unknown or log-less service {service!r}; try one of {choices}",
                },
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            tail = int((params.get("tail") or ["200"])[0])
        except ValueError:
            self.send_json({"ok": False, "error": "tail must be an integer"}, status=HTTPStatus.BAD_REQUEST)
            return
        tail = max(10, min(1000, tail))
        lines = tail_lines(log_path, count=tail)
        self.send_json({"ok": True, "service": service, "log_path": log_path, "lines": lines})

    def read_json_body(self):
        """Returns (payload, error). Never trusts the client's JSON."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None, "Content-Length must be an integer"
        if length < 0 or length > 64 * 1024:
            return None, "Body too large (64 KiB max)"
        try:
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            return None, f"Invalid JSON: {exc}"
        if not isinstance(payload, dict):
            return None, "Body must be a JSON object"
        return payload, None

    def do_POST(self):
        try:
            self.handle_post()
        except Exception:
            # Any unexpected failure must still answer the browser with JSON,
            # not by dropping the connection mid-request.
            logger.exception("Unhandled error for POST %s", self.path)
            try:
                self.send_json(
                    {"ok": False, "message": "Internal dashboard error; see the log"},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
            except Exception:
                pass

    def handle_post(self):
        path = urlparse(self.path).path
        if path.startswith("/api/action/restart/"):
            svc = path.split("/api/action/restart/", 1)[1]
            if svc not in ALLOWED_RESTARTS:
                self.send_json(
                    {"ok": False, "message": f"Service '{svc}' is not allowed"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            with service_lock(svc):
                rc, out, err = run_cmd(["rc-service", svc, "restart"], timeout=20)
            invalidate_status_cache()
            self.send_json({
                "ok": rc == 0,
                "message": f"Restarted {svc}" if rc == 0 else f"Failed to restart {svc}: {err or out}",
            }, status=HTTPStatus.OK if rc == 0 else HTTPStatus.INTERNAL_SERVER_ERROR)
        elif path == "/api/action/lbu-commit":
            with _LBU_LOCK:
                rc, out, err = run_cmd(LBU_COMMAND, timeout=LBU_TIMEOUT)
            invalidate_status_cache()
            self.send_json({
                "ok": rc == 0,
                "message": "LBU committed to SD card" if rc == 0 else f"LBU commit failed: {err or out}",
            }, status=HTTPStatus.OK if rc == 0 else HTTPStatus.INTERNAL_SERVER_ERROR)
        elif path in ("/api/action/volume", "/api/action/mute"):
            payload, err = self.read_json_body()
            if err:
                self.send_json({"ok": False, "message": err}, status=HTTPStatus.BAD_REQUEST)
                return
            percent, muted = None, None
            if path.endswith("volume"):
                if payload.get("percent") is None:
                    self.send_json({"ok": False, "message": "percent is required"},
                                   status=HTTPStatus.BAD_REQUEST)
                    return
                try:
                    percent = int(payload["percent"])
                except (TypeError, ValueError):
                    self.send_json({"ok": False, "message": "percent must be an integer"},
                                   status=HTTPStatus.BAD_REQUEST)
                    return
                if not 0 <= percent <= 100:
                    self.send_json({"ok": False, "message": "percent must be 0-100"},
                                   status=HTTPStatus.BAD_REQUEST)
                    return
            else:
                if not isinstance(payload.get("muted"), bool):
                    self.send_json({"ok": False, "message": "muted must be true or false"},
                                   status=HTTPStatus.BAD_REQUEST)
                    return
                muted = payload["muted"]
            zone_id = str(payload.get("zone") or "").lower().strip()
            with _MIXER_LOCK:
                ok, msg, state = set_zone_volume(zone_id, percent=percent, muted=muted)
            if ok:
                invalidate_status_cache()
            self.send_json(
                {"ok": ok, "message": msg, "mixer": state},
                status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
            )
        elif path == "/api/roc/config":
            payload, err = self.read_json_body()
            if err:
                self.send_json({"ok": False, "message": err}, status=HTTPStatus.BAD_REQUEST)
                return
            zone, latency_ms, fec_code, verr = validate_roc_payload(payload)
            if verr:
                self.send_json({"ok": False, "message": verr}, status=HTTPStatus.BAD_REQUEST)
                return
            with _ROC_LOCK:
                ok, msg, cfg = apply_roc_config(zone, latency_ms, fec_code)
            if ok:
                invalidate_status_cache()
            self.send_json(
                {"ok": ok, "message": msg, "zones": cfg},
                status=HTTPStatus.OK if ok else HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        else:
            self.send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)


def main():
    logging.basicConfig(
        level=os.environ.get("DASHBOARD_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    port = int(os.environ.get("DASHBOARD_PORT", "80"))
    host = os.environ.get("DASHBOARD_HOST", "0.0.0.0")
    get_cpu_metrics()
    get_network_metrics()
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    print(f"Starting Pi Sendspin Dashboard v{APP_VERSION} on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
