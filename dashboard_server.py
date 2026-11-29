#!/usr/bin/env python3
"""Lightweight web dashboard for the Raspberry Pi Sendspin dual-zone audio receiver."""

import fcntl
import glob
import importlib.metadata
import json
import os
import re
import shlex
import socket
import struct
import subprocess
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

APP_VERSION = "1.1.0"

ZONES = [
    {
        "id": "boss",
        "service": "sendspin.boss",
        "conf": "/etc/conf.d/sendspin.boss",
        "log": "/var/log/sendspin.boss.log",
        "default_card": 0,
        "mixer": "Digital",
        "hardware_label": "Allo Boss DAC (I2S)",
    },
    {
        "id": "usb",
        "service": "sendspin.usb",
        "conf": "/etc/conf.d/sendspin.usb",
        "log": "/var/log/sendspin.usb.log",
        "default_card": 1,
        "mixer": "Headphone",
        "hardware_label": "Apple USB-C 3.5mm DAC",
    },
]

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

ALLOWED_RESTARTS = {
    "sendspin.boss",
    "sendspin.usb",
    "pipewire-system",
    "wireplumber-system",
    "roc-receivers",
    "monitor-usb-dac",
    "beszel-agent",
}

LBU_WATCH_PATHS = [
    "/etc/sendspin/boss/identity-daemon.json",
    "/etc/sendspin/boss/pairing-store-daemon.json",
    "/etc/sendspin/usb/identity-daemon.json",
    "/etc/sendspin/usb/pairing-store-daemon.json",
    "/etc/conf.d/sendspin.boss",
    "/etc/conf.d/sendspin.usb",
    "/etc/conf.d/beszel-agent",
    "/etc/conf.d/pi-dashboard",
    "/etc/asound.conf",
    "/etc/roc-receivers.json",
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
_ACTION_LOCK = threading.Lock()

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
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return default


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
                "modified_at": datetime.fromtimestamp(apkovl_mtime, tz=timezone.utc).isoformat(),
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
        "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S %Z").strip(),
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


def get_alsa_playback_state(card_idx):
    card_dir = f"/proc/asound/card{card_idx}"
    if not os.path.isdir(card_dir):
        return {"present": False, "state": "disconnected", "hw_params": None}

    status_text = read_text(os.path.join(card_dir, "pcm0p/sub0/status")).strip()
    hw_text = read_text(os.path.join(card_dir, "pcm0p/sub0/hw_params")).strip()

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

    return {"present": True, "state": state, "hw_params": hw_info or None}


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


def parse_sendspin_log(log_path, has_paired_records=False):
    content = read_text(log_path)
    lines = content.splitlines()
    recent = lines[-100:] if lines else []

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

    # Fallback: check full log history for last historical pairing code if none in current run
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
        args = parse_sendspin_args(conf.get("SENDSPIN_ARGS", ""))
        name = conf.get("SENDSPIN_NAME", zone["service"])
        manufacturer = conf.get("SENDSPIN_MANUFACTURER")
        port = int(args["port"]) if args.get("port", "").isdigit() else None
        card_idx = int(args["audio-device"]) if args.get("audio-device", "").isdigit() else zone["default_card"]
        settings_dir = args.get("settings-dir")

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
            logs = read_text(svc["log"]).splitlines()[-60:]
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
    cfg_raw = read_text("/etc/roc-receivers.json")
    zones = {}
    if cfg_raw:
        try:
            zones = json.loads(cfg_raw)
        except json.JSONDecodeError:
            zones = {}
    return {
        "service_status": get_service_status_fast("roc-receivers"),
        "zones": zones,
    }


def apply_roc_config(payload):
    cfg_path = "/etc/roc-receivers.json"
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}

    target_zone = str(payload.get("zone") or "").lower().strip()
    targets = [target_zone] if target_zone in ("kitchen", "deck") else ["kitchen", "deck"]
    for z in targets:
        if z not in cfg or not isinstance(cfg[z], dict):
            continue
        if "latency_ms" in payload and payload["latency_ms"] is not None:
            cfg[z]["latency_ms"] = max(10, min(500, int(payload["latency_ms"])))
        if "fec_code" in payload and payload["fec_code"] in ("disable", "rs8m", "ldpc"):
            cfg[z]["fec_code"] = payload["fec_code"]

    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)

    rc1, out1, err1 = run_cmd(["/usr/bin/configure-roc-receivers"], timeout=5)
    if rc1 != 0:
        return False, f"configure-roc-receivers failed: {err1 or out1}", cfg
    rc2, out2, err2 = run_cmd(["rc-service", "roc-receivers", "restart"], timeout=15)
    if rc2 != 0:
        return False, f"roc-receivers restart failed: {err2 or out2}", cfg
    return True, "Updated ROC receiver config", cfg


def collect_full_status():
    procs = scan_processes()
    return {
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


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sendspin Pi Dashboard</title>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #131a26;
    --panel-2: #192232;
    --border: #253147;
    --text: #e6edf7;
    --muted: #8fa1bc;
    --accent: #3b82f6;
    --accent-soft: rgba(59, 130, 246, 0.14);
    --green: #22c55e;
    --green-soft: rgba(34, 197, 94, 0.14);
    --amber: #f59e0b;
    --amber-soft: rgba(245, 158, 11, 0.15);
    --red: #ef4444;
    --red-soft: rgba(239, 68, 68, 0.15);
    --cyan: #06b6d4;
    --radius: 14px;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: radial-gradient(circle at top right, #162033 0%, var(--bg) 45%);
    color: var(--text);
    font-family: var(--sans);
    line-height: 1.45;
    min-height: 100vh;
  }
  .container {
    max-width: 1320px;
    margin: 0 auto;
    padding: 20px 18px 48px;
  }
  header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    padding: 16px 20px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    margin-bottom: 18px;
  }
  .title-block h1 {
    margin: 0;
    font-size: 1.3rem;
    font-weight: 700;
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .subtitle {
    margin-top: 4px;
    font-size: 0.84rem;
    color: var(--muted);
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
  }
  .controls {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  button {
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 7px 12px;
    font-size: 0.82rem;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.15s, border-color 0.15s;
  }
  button:hover { background: #212d42; border-color: #3a4c6d; }
  button.primary {
    background: var(--accent-soft);
    border-color: rgba(59, 130, 246, 0.45);
    color: #93c5fd;
  }
  button.primary:hover { background: rgba(59, 130, 246, 0.25); }
  button.warn {
    background: var(--amber-soft);
    border-color: rgba(245, 158, 11, 0.45);
    color: #fcd34d;
  }
  button.ok-btn {
    background: var(--green-soft);
    border-color: rgba(34, 197, 94, 0.35);
    color: #86efac;
  }
  button.sm {
    padding: 4px 9px;
    font-size: 0.75rem;
    border-radius: 7px;
  }
  button:disabled { opacity: 0.55; cursor: not-allowed; }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 0.76rem;
    font-weight: 600;
    border: 1px solid transparent;
    white-space: nowrap;
  }
  .dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: currentColor;
  }
  .pill.ok { color: #4ade80; background: var(--green-soft); border-color: rgba(34, 197, 94, 0.3); }
  .pill.warn { color: #fbbf24; background: var(--amber-soft); border-color: rgba(245, 158, 11, 0.3); }
  .pill.bad { color: #f87171; background: var(--red-soft); border-color: rgba(239, 68, 68, 0.3); }
  .pill.info { color: #60a5fa; background: var(--accent-soft); border-color: rgba(59, 130, 246, 0.3); }
  .pill.muted { color: var(--muted); background: rgba(143, 161, 188, 0.1); border-color: var(--border); }

  .section-title {
    font-size: 0.84rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--muted);
    margin: 20px 0 10px;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }

  .pairing-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(310px, 1fr));
    gap: 14px;
    margin-bottom: 18px;
  }
  .pairing-card {
    background: linear-gradient(135deg, rgba(59,130,246,0.10), rgba(6,182,212,0.04));
    border: 1px solid rgba(59, 130, 246, 0.3);
    border-radius: var(--radius);
    padding: 16px 18px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
  }
  .pairing-card.active-pin {
    background: linear-gradient(135deg, rgba(245,158,11,0.18), rgba(6,182,212,0.10));
    border-color: rgba(245, 158, 11, 0.65);
    box-shadow: 0 0 20px rgba(245, 158, 11, 0.12);
  }
  .pairing-code {
    font-family: var(--mono);
    font-size: 1.9rem;
    font-weight: 800;
    letter-spacing: 0.08em;
    color: #fff;
  }
  .pairing-code.dimmed {
    font-size: 1.35rem;
    color: var(--muted);
  }
  .pairing-meta { font-size: 0.8rem; color: var(--muted); margin-top: 2px; }

  .zones-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(420px, 1fr));
    gap: 16px;
  }
  @media (max-width: 500px) {
    .zones-grid { grid-template-columns: 1fr; }
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 18px;
  }
  .card-header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
    margin-bottom: 14px;
  }
  .card-title { font-size: 1.08rem; font-weight: 700; margin: 0; }
  .card-sub { font-size: 0.8rem; color: var(--muted); margin-top: 2px; }

  .kv-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px 14px;
    margin-bottom: 12px;
  }
  .kv-label { font-size: 0.73rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
  .kv-val { font-size: 0.88rem; font-weight: 600; margin-top: 2px; word-break: break-all; }
  .mono { font-family: var(--mono); font-size: 0.82rem; }

  .bar-wrap { margin-top: 8px; }
  .bar-head { display: flex; justify-content: space-between; font-size: 0.78rem; color: var(--muted); margin-bottom: 4px; }
  .bar-track {
    width: 100%;
    height: 8px;
    background: #0d121c;
    border-radius: 999px;
    overflow: hidden;
    border: 1px solid var(--border);
  }
  .bar-fill {
    height: 100%;
    border-radius: 999px;
    background: var(--accent);
    transition: width 0.3s ease;
  }
  .bar-fill.ok { background: var(--green); }
  .bar-fill.warn { background: var(--amber); }
  .bar-fill.bad { background: var(--red); }

  .health-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
    gap: 14px;
  }
  .metric-big {
    font-size: 1.65rem;
    font-weight: 800;
    margin: 4px 0;
  }
  .metric-sub {
    font-size: 0.8rem;
    color: var(--muted);
  }

  .services-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
    gap: 10px;
  }
  .service-tile {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 11px;
    padding: 12px 14px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }

  .tabs {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-bottom: 10px;
  }
  .tab-btn.active {
    background: var(--accent-soft);
    border-color: rgba(59, 130, 246, 0.55);
    color: #93c5fd;
  }
  .log-box {
    background: #070a10;
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 12px 14px;
    font-family: var(--mono);
    font-size: 0.77rem;
    line-height: 1.5;
    max-height: 360px;
    overflow-y: auto;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .log-line.pair { color: #67e8f9; background: rgba(6, 182, 212, 0.12); padding: 1px 4px; border-radius: 4px; }
  .log-line.err { color: #fca5a5; }
  .log-line.warn { color: #fcd34d; }

  .toast {
    position: fixed;
    bottom: 18px;
    right: 18px;
    background: var(--panel-2);
    border: 1px solid var(--accent);
    color: var(--text);
    padding: 10px 14px;
    border-radius: 10px;
    font-size: 0.84rem;
    box-shadow: 0 10px 30px rgba(0,0,0,0.45);
    display: none;
    z-index: 999;
  }
  .alert-banner {
    background: var(--amber-soft);
    border: 1px solid rgba(245, 158, 11, 0.4);
    color: #fde68a;
    border-radius: 10px;
    padding: 9px 12px;
    font-size: 0.8rem;
    margin-top: 10px;
  }
</style>
</head>
<body>
<div class="container">
  <header>
    <div class="title-block">
      <h1>
        <span>Raspberry Pi Sendspin Dashboard</span>
        <span id="overall-badge" class="pill muted"><span class="dot"></span>Connecting...</span>
      </h1>
      <div class="subtitle" id="sys-subtitle">Loading host info...</div>
    </div>
    <div class="controls">
      <span id="last-updated" class="metric-sub" style="margin-right:6px;">--</span>
      <button id="toggle-auto" class="primary" onclick="toggleAuto()">Auto-refresh: ON (3s)</button>
      <button onclick="fetchStatus()">Refresh Now</button>
      <button id="lbu-btn" class="ok-btn" onclick="commitLbu()">Commit LBU</button>
    </div>
  </header>

  <div class="section-title">
    <span>Pairing Codes &amp; Client Identity</span>
    <span style="font-weight:400; text-transform:none; letter-spacing:0;">Highlights active 6-digit PIN requests from Music Assistant</span>
  </div>
  <div class="pairing-grid" id="pairing-grid"></div>

  <div class="section-title"><span>Sendspin Audio Zones</span></div>
  <div class="zones-grid" id="zones-grid"></div>

  <div class="section-title"><span>Bluetooth / ROC Network Receivers (PipeWire Mixer)</span></div>
  <div class="zones-grid" id="roc-grid"></div>

  <div class="section-title"><span>Raspberry Pi Health</span></div>
  <div class="health-grid" id="health-grid"></div>

  <div class="section-title"><span>Background Services &amp; Monitoring</span></div>
  <div class="services-grid" id="services-grid"></div>

  <div class="section-title"><span>Live Logs</span></div>
  <div class="card">
    <div class="tabs" id="log-tabs"></div>
    <div class="log-box" id="log-box">Loading logs...</div>
  </div>
</div>

<div id="toast" class="toast"></div>

<script>
let autoRefresh = true;
let timerId = null;
let activeLogTab = "sendspin.boss";
let latestData = null;

function esc(s) {
  if (s === null || s === undefined) return "";
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function fmtUptime(sec) {
  if (sec === null || sec === undefined) return "--";
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (d > 0) return `${d}d ${h}h ${m}m`;
  if (h > 0) return `${h}h ${m}m ${s}s`;
  return `${m}m ${s}s`;
}

function fmtRate(bps) {
  if (bps === null || bps === undefined) return "--";
  if (bps < 1024) return `${bps.toFixed(0)} B/s`;
  if (bps < 1048576) return `${(bps / 1024).toFixed(1)} KB/s`;
  return `${(bps / 1048576).toFixed(2)} MB/s`;
}

function fmtDate(iso) {
  if (!iso) return "--";
  try {
    return new Date(iso).toLocaleString();
  } catch {
    return iso;
  }
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = "none"; }, 3200);
}

function copyText(text, label) {
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(() => showToast(`Copied ${label}: ${text}`));
  } else {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    document.body.removeChild(ta);
    showToast(`Copied ${label}: ${text}`);
  }
}

function statusPill(status, warning) {
  if (warning) {
    return `<span class="pill warn" title="${esc(warning)}"><span class="dot"></span>${esc(warning)}</span>`;
  }
  if (status === "started" || status === "playing" || status === "up") {
    return `<span class="pill ok"><span class="dot"></span>${esc(status)}</span>`;
  }
  if (status === "idle" || status === "active") {
    return `<span class="pill info"><span class="dot"></span>${esc(status)}</span>`;
  }
  if (status === "stopped" || status === "disconnected") {
    return `<span class="pill warn"><span class="dot"></span>${esc(status)}</span>`;
  }
  return `<span class="pill bad"><span class="dot"></span>${esc(status)}</span>`;
}

function barClass(pct) {
  if (pct >= 85) return "bad";
  if (pct >= 70) return "warn";
  return "ok";
}

function toggleAuto() {
  autoRefresh = !autoRefresh;
  const btn = document.getElementById("toggle-auto");
  btn.textContent = autoRefresh ? "Auto-refresh: ON (3s)" : "Auto-refresh: PAUSED";
  btn.classList.toggle("primary", autoRefresh);
  if (autoRefresh) scheduleNext();
  else clearTimeout(timerId);
}

function scheduleNext() {
  clearTimeout(timerId);
  if (autoRefresh && !document.hidden) {
    timerId = setTimeout(fetchStatus, 3000);
  }
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && autoRefresh) {
    fetchStatus();
  } else {
    clearTimeout(timerId);
  }
});

async function restartService(svc) {
  if (!confirm(`Restart ${svc}?`)) return;
  try {
    const r = await fetch(`/api/action/restart/${encodeURIComponent(svc)}`, { method: "POST" });
    const j = await r.json();
    showToast(j.message || (j.ok ? `Restarted ${svc}` : `Failed to restart ${svc}`));
    setTimeout(fetchStatus, 900);
  } catch (e) {
    showToast("Action failed: " + e.message);
  }
}

async function commitLbu() {
  if (!confirm("Commit current Alpine overlay & pairing files to SD card (lbu commit -d)?")) return;
  showToast("Running lbu commit -d...");
  try {
    const r = await fetch("/api/action/lbu-commit", { method: "POST" });
    const j = await r.json();
    showToast(j.message || (j.ok ? "LBU committed to SD card" : "LBU commit failed"));
    fetchStatus();
  } catch (e) {
    showToast("LBU commit failed: " + e.message);
  }
}

function render(data) {
  latestData = data;
  const sys = data.system;
  const zonesOk = data.zones.every(z => z.service_status === "started" || (z.id === "usb" && !z.alsa.present));
  const svcWarnings = data.services.filter(s => s.warning);
  const badge = document.getElementById("overall-badge");
  if (data.thermal.undervoltage) {
    badge.className = "pill bad";
    badge.innerHTML = `<span class="dot"></span>Under-voltage Alert`;
  } else if (!zonesOk || svcWarnings.length) {
    badge.className = "pill warn";
    badge.innerHTML = `<span class="dot"></span>${svcWarnings.length ? esc(svcWarnings[0].service + ": " + svcWarnings[0].warning) : "Degraded"}`;
  } else {
    badge.className = "pill ok";
    badge.innerHTML = `<span class="dot"></span>Healthy`;
  }

  // LBU Commit Button indicator
  const apkovl = data.storage.apkovl;
  const uncommitted = (apkovl && apkovl.uncommitted_files) ? apkovl.uncommitted_files : [];
  const lbuBtn = document.getElementById("lbu-btn");
  if (uncommitted.length > 0) {
    lbuBtn.className = "warn";
    lbuBtn.textContent = `Commit LBU (${uncommitted.length} unsaved)`;
    lbuBtn.title = "Modified since last SD card commit:\n" + uncommitted.join("\n");
  } else {
    lbuBtn.className = "ok-btn";
    lbuBtn.textContent = "LBU Synced";
    lbuBtn.title = "All tracked Sendspin & service configs are saved in apkovl.tar.gz";
  }

  const primaryIp = (data.network.find(n => n.ips.length) || { ips: [] }).ips[0] || "--";
  document.getElementById("sys-subtitle").innerHTML = [
    `<span>Host: <strong>${esc(sys.hostname)}</strong> (${esc(primaryIp)})</span>`,
    `<span>Alpine ${esc(sys.alpine_release)} (${esc(sys.arch)})</span>`,
    `<span>Kernel ${esc(sys.kernel)}</span>`,
    `<span>Sendspin <strong>${esc(sys.sendspin_version)}</strong> / aiosendspin ${esc(sys.aiosendspin_version)}</span>`,
    `<span>Uptime: <strong>${fmtUptime(sys.uptime_seconds)}</strong></span>`,
  ].join("");
  document.getElementById("last-updated").textContent = `Updated ${sys.server_time}`;

  // Pairing spotlight
  document.getElementById("pairing-grid").innerHTML = data.zones.map(z => {
    const ps = z.pairing_store || {};
    const recs = ps.records || [];
    const pairedText = recs.length
      ? `${recs.length} paired record${recs.length > 1 ? "s" : ""} (last used: ${fmtDate(recs[0].last_used_at || recs[0].created_at)})`
      : "No paired servers stored yet";
    const code = z.latest_pairing_code;
    const isActivePin = z.pairing_code_active;
    const codeLabel = isActivePin
      ? "Active pairing request — enter this PIN in Music Assistant"
      : (code ? "Last used pairing code (already admitted/paired)" : "No pairing code requested yet");

    return `
      <div class="pairing-card ${isActivePin ? "active-pin" : ""}">
        <div>
          <div style="font-size:0.86rem; font-weight:700;">${esc(z.name)} <span style="color:var(--muted); font-weight:500;">(${esc(z.service)})</span></div>
          <div class="pairing-code ${!isActivePin && code ? "dimmed" : ""}">${code ? esc(code) : "------"}</div>
          <div class="pairing-meta">${esc(codeLabel)}</div>
          <div class="pairing-meta">${esc(pairedText)}</div>
          <div class="pairing-meta mono">ID: ${esc(z.client_id || "--")}</div>
        </div>
        <div style="display:flex; flex-direction:column; gap:6px; align-items:flex-end;">
          ${isActivePin ? `<span class="pill warn"><span class="dot"></span>Awaiting PIN</span>` : (recs.length ? `<span class="pill ok"><span class="dot"></span>Paired</span>` : `<span class="pill info"><span class="dot"></span>Unpaired Access</span>`)}
          ${code ? `<button class="${isActivePin ? "primary" : ""}" onclick="copyText('${esc(code)}', 'pairing code')">Copy Code</button>` : ""}
        </div>
      </div>
    `;
  }).join("");

  // Zones
  document.getElementById("zones-grid").innerHTML = data.zones.map(z => {
    const mixer = z.mixer;
    const volPct = mixer && mixer.percent !== null ? mixer.percent : (z.last_volume_pct ?? 0);
    const alsaState = z.alsa.present ? z.alsa.state : "disconnected";
    const hw = z.alsa.hw_params ? `${z.alsa.hw_params.format || ""} ${z.alsa.hw_params.rate ? z.alsa.hw_params.rate + "Hz" : ""} ${z.alsa.hw_params.channels ? z.alsa.hw_params.channels + "ch" : ""}`.trim() : "";
    const usbWarning = (z.id === "usb" && !z.alsa.present)
      ? `<div class="alert-banner">USB DAC not detected (<code>card 1</code> absent). The Apple USB-C DAC only registers as an ALSA device when a 3.5mm cable is plugged into the jack.</div>`
      : "";

    return `
      <div class="card">
        <div class="card-header">
          <div>
            <h2 class="card-title">${esc(z.name)}</h2>
            <div class="card-sub">${esc(z.hardware_label)} &bull; ${esc(z.service)} &bull; Port ${esc(z.port)}</div>
          </div>
          <div style="display:flex; gap:6px; align-items:center;">
            ${statusPill(z.service_status)}
            <button class="sm" onclick="restartService('${esc(z.service)}')">Restart</button>
          </div>
        </div>

        <div class="kv-grid">
          <div>
            <div class="kv-label">Playback / ALSA</div>
            <div class="kv-val">${statusPill(alsaState)} ${hw ? `<span class="mono">${esc(hw)}</span>` : ""}</div>
          </div>
          <div>
            <div class="kv-label">Connected Server</div>
            <div class="kv-val">${esc(z.admitted_server || "Waiting for connection")}</div>
          </div>
          <div>
            <div class="kv-label">Stream Format / Delay</div>
            <div class="kv-val">${esc(z.audio_format || "--")} ${z.server_delay ? `(${esc(z.server_delay)})` : ""}</div>
          </div>
          <div>
            <div class="kv-label">Manufacturer / Process</div>
            <div class="kv-val">${esc(z.manufacturer || "Default")} &bull; ${z.process ? `PID ${z.process.pid} (${z.process.rss_mb} MB)` : "Not running"}</div>
          </div>
          <div>
            <div class="kv-label">Audio Card</div>
            <div class="kv-val">${z.card_info ? `card ${z.audio_device}: ${esc(z.card_info.short_name)}` : `card ${z.audio_device} (absent)`}</div>
          </div>
          <div>
            <div class="kv-label">Settings Dir</div>
            <div class="kv-val mono">${esc(z.settings_dir || "--")}</div>
          </div>
        </div>

        <div class="bar-wrap">
          <div class="bar-head">
            <span>Hardware Mixer Volume (${mixer ? esc(mixer.control) : "Unavailable"})</span>
            <span>${mixer ? `${mixer.percent}% (${esc(mixer.db || "")})${mixer.muted ? " [MUTED]" : ""}` : "--"}</span>
          </div>
          <div class="bar-track"><div class="bar-fill ${mixer && mixer.muted ? "warn" : ""}" style="width:${volPct}%"></div></div>
        </div>
        ${usbWarning}
      </div>
    `;
  }).join("");

  // ROC Receivers
  const roc = data.roc || { service_status: "unknown", zones: {} };
  const rocEntries = Object.entries(roc.zones || {});
  document.getElementById("roc-grid").innerHTML = rocEntries.length
    ? rocEntries.map(([zid, zc]) => `
      <div class="card">
        <div class="card-header">
          <div>
            <h2 class="card-title">ROC Receiver: ${esc(zid.toUpperCase())}</h2>
            <div class="card-sub">UDP ${esc(zc.source_port)} / ${esc(zc.repair_port)} / ${esc(zc.control_port)} &rarr; ${esc(zc.target_node)}</div>
          </div>
          ${statusPill(roc.service_status)}
        </div>
        <div class="kv-grid">
          <div><div class="kv-label">Target Latency</div><div class="kv-val">${esc(zc.latency_ms)} ms</div></div>
          <div><div class="kv-label">FEC Mode</div><div class="kv-val mono">${esc(zc.fec_code)}</div></div>
        </div>
      </div>
    `).join("")
    : `<div class="card"><div class="muted">ROC receivers not configured yet.</div></div>`;

  // System Health
  const cpu = data.cpu;
  const th = data.thermal;
  const mem = data.memory;
  const st = data.storage;
  const net = data.network.find(n => n.state === "up") || data.network[0];
  const tempClass = th.temp_c === null ? "ok" : (th.temp_c >= 75 ? "bad" : (th.temp_c >= 60 ? "warn" : "ok"));
  const tempPct = th.temp_c === null ? 0 : Math.min(100, Math.max(0, (th.temp_c / 85) * 100));

  document.getElementById("health-grid").innerHTML = `
    <div class="card">
      <div class="kv-label">CPU Load &amp; Clock</div>
      <div class="metric-big">${cpu.usage_pct !== null ? cpu.usage_pct + "%" : "--"}</div>
      <div class="metric-sub">Load: ${cpu.load_1m.toFixed(2)} / ${cpu.load_5m.toFixed(2)} / ${cpu.load_15m.toFixed(2)} &bull; ${cpu.freq_mhz || "--"} MHz (${cpu.cores} cores)</div>
      <div class="bar-wrap"><div class="bar-track"><div class="bar-fill ${barClass(cpu.usage_pct || 0)}" style="width:${cpu.usage_pct || 0}%"></div></div></div>
    </div>

    <div class="card">
      <div class="kv-label">Thermal &amp; Power</div>
      <div class="metric-big">${th.temp_c !== null ? th.temp_c + " &deg;C" : "--"}</div>
      <div class="metric-sub">Power Rail: ${th.undervoltage === null ? "Unknown" : (th.undervoltage ? '<strong style="color:#f87171;">UNDERVOLTAGE</strong>' : '<strong style="color:#4ade80;">OK (No throttling)</strong>')}</div>
      <div class="bar-wrap"><div class="bar-track"><div class="bar-fill ${tempClass}" style="width:${tempPct}%"></div></div></div>
    </div>

    <div class="card">
      <div class="kv-label">RAM (Diskless Overlay)</div>
      <div class="metric-big">${mem.used_mb} <span style="font-size:0.95rem; font-weight:500; color:var(--muted);">/ ${mem.total_mb} MB</span></div>
      <div class="metric-sub">Available: ${mem.available_mb} MB &bull; Cache: ${mem.cache_mb} MB &bull; Swap: ${mem.swap_total_mb} MB</div>
      <div class="bar-wrap"><div class="bar-track"><div class="bar-fill ${barClass(mem.used_pct)}" style="width:${mem.used_pct}%"></div></div></div>
    </div>

    <div class="card">
      <div class="kv-label">tmpfs Root (/)</div>
      <div class="metric-big">${st.ram_root ? st.ram_root.used_pct + "%" : "--"}</div>
      <div class="metric-sub">${st.ram_root ? `${st.ram_root.used_mb} / ${st.ram_root.total_mb} MB (${st.ram_root.free_mb} MB free)` : "--"}</div>
      <div class="bar-wrap"><div class="bar-track"><div class="bar-fill ${barClass(st.ram_root ? st.ram_root.used_pct : 0)}" style="width:${st.ram_root ? st.ram_root.used_pct : 0}%"></div></div></div>
    </div>

    <div class="card">
      <div class="kv-label">SD Card &amp; LBU Backup</div>
      <div class="metric-big">${st.sd_boot ? st.sd_boot.used_pct + "%" : "--"}</div>
      <div class="metric-sub">
        ${st.sd_boot ? `${st.sd_boot.used_mb} / ${st.sd_boot.total_mb} MB` : "--"} &bull;
        ${st.apkovl ? `Overlay: ${st.apkovl.size_mb} MB (${fmtDate(st.apkovl.modified_at)})` : "No apkovl"}
        ${uncommitted.length ? `<br><strong style="color:#fbbf24;">${uncommitted.length} file(s) modified since last commit</strong>` : ""}
      </div>
      <div class="bar-wrap"><div class="bar-track"><div class="bar-fill ${barClass(st.sd_boot ? st.sd_boot.used_pct : 0)}" style="width:${st.sd_boot ? st.sd_boot.used_pct : 0}%"></div></div></div>
    </div>

    <div class="card">
      <div class="kv-label">Network (${net ? esc(net.name) : "--"})</div>
      <div class="metric-big" style="font-size:1.25rem; margin:8px 0;">${net && net.ips.length ? esc(net.ips[0]) : "No IP"}</div>
      <div class="metric-sub">
        ${net ? `${esc(net.state)}${net.speed_mbps ? " @ " + net.speed_mbps + " Mbps" : ""}` : "--"}<br>
        RX: ${net ? fmtRate(net.rx_bps) : "--"} (${net ? net.rx_mb : "--"} MB) &bull; TX: ${net ? fmtRate(net.tx_bps) : "--"} (${net ? net.tx_mb : "--"} MB)
      </div>
    </div>
  `;

  // Aux services
  document.getElementById("services-grid").innerHTML = data.services.map(s => `
    <div class="service-tile">
      <div>
        <div style="font-weight:700; font-size:0.88rem;">${esc(s.label)}</div>
        <div class="mono" style="color:var(--muted); font-size:0.76rem;">${esc(s.service)}</div>
      </div>
      <div style="display:flex; align-items:center; gap:6px;">
        ${statusPill(s.status, s.warning)}
        ${s.restartable ? `<button class="sm" onclick="restartService('${esc(s.service)}')">Restart</button>` : ""}
      </div>
    </div>
  `).join("");

  // Log tabs
  const logSources = [
    ...data.zones.map(z => ({ id: z.service, label: `${z.name} (${z.service})`, lines: z.recent_logs })),
    ...data.services.filter(s => s.log_path).map(s => ({ id: s.service, label: s.service, lines: s.recent_logs })),
  ];
  if (!logSources.some(s => s.id === activeLogTab) && logSources.length) {
    activeLogTab = logSources[0].id;
  }
  document.getElementById("log-tabs").innerHTML = logSources.map(s => `
    <button class="tab-btn ${s.id === activeLogTab ? "active" : ""}" onclick="selectLogTab('${esc(s.id)}')">${esc(s.label)}</button>
  `).join("");

  const currentLog = logSources.find(s => s.id === activeLogTab);
  const logBox = document.getElementById("log-box");
  const wasAtBottom = Math.abs(logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight) < 30;
  logBox.innerHTML = (currentLog && currentLog.lines.length)
    ? currentLog.lines.map(line => {
        let cls = "log-line";
        if (/pairing code/i.test(line)) cls += " pair";
        else if (/ERROR|CRITICAL|Traceback/i.test(line)) cls += " err";
        else if (/WARN/i.test(line)) cls += " warn";
        return `<div class="${cls}">${esc(line)}</div>`;
      }).join("")
    : `<div class="muted">No log entries found.</div>`;
  if (wasAtBottom || !logBox.dataset.initialized) {
    logBox.scrollTop = logBox.scrollHeight;
    logBox.dataset.initialized = "1";
  }
}

function selectLogTab(id) {
  activeLogTab = id;
  if (latestData) render(latestData);
}

async function fetchStatus() {
  try {
    const resp = await fetch("/api/status", { cache: "no-store" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    render(data);
  } catch (e) {
    const badge = document.getElementById("overall-badge");
    badge.className = "pill bad";
    badge.innerHTML = `<span class="dot"></span>Disconnected`;
  } finally {
    scheduleNext();
  }
}

fetchStatus();
</script>
</body>
</html>
"""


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
        path = urlparse(self.path).path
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
        elif path == "/api/health":
            self.send_json({"ok": True, "version": APP_VERSION})
        else:
            self.send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self):
        path = urlparse(self.path).path
        if path.startswith("/api/action/restart/"):
            svc = path.split("/api/action/restart/", 1)[1]
            if svc not in ALLOWED_RESTARTS:
                self.send_json({"ok": False, "message": f"Service '{svc}' is not allowed"}, status=HTTPStatus.BAD_REQUEST)
                return
            with _ACTION_LOCK:
                rc, out, err = run_cmd(["rc-service", svc, "restart"], timeout=20)
            self.send_json({
                "ok": rc == 0,
                "message": f"Restarted {svc}" if rc == 0 else f"Failed to restart {svc}: {err or out}",
            }, status=HTTPStatus.OK if rc == 0 else HTTPStatus.INTERNAL_SERVER_ERROR)
        elif path == "/api/action/lbu-commit":
            with _ACTION_LOCK:
                rc, out, err = run_cmd(["lbu", "commit", "-d"], timeout=30)
            self.send_json({
                "ok": rc == 0,
                "message": "LBU committed to SD card" if rc == 0 else f"LBU commit failed: {err or out}",
            }, status=HTTPStatus.OK if rc == 0 else HTTPStatus.INTERNAL_SERVER_ERROR)
        elif path == "/api/roc/config":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                self.send_json({"ok": False, "message": f"Invalid JSON: {exc}"}, status=HTTPStatus.BAD_REQUEST)
                return
            with _ACTION_LOCK:
                ok, msg, cfg = apply_roc_config(payload)
            self.send_json(
                {"ok": ok, "message": msg, "zones": cfg},
                status=HTTPStatus.OK if ok else HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        else:
            self.send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)


def main():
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
