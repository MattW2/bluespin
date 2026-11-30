#!/usr/bin/env python3
"""From-scratch provisioning for the Alpine receiver Pi.

The OpenRC, PipeWire, WirePlumber, ALSA and helper-script payloads live in
``receiver/system/`` and are uploaded verbatim (with a single path token in the
Sendspin init script). Nothing is generated as a shell heredoc.

    python -m fleet deploy receiver             # full bootstrap
    python -m fleet deploy receiver --dry-run   # show mutations only
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from pathlib import Path

from .. import pi as pc
from ..zones import Zone, ZoneError, dashboard_payload, load_zones, roc_defaults

ROOT_DIR = Path(__file__).resolve().parents[2]
SYSTEM_DIR = ROOT_DIR / "receiver" / "system"

# (local path under receiver/system, remote path, mode)
SYSTEM_FILES: tuple[tuple[str, str, int], ...] = (
    ("alsa/asound.conf", "/etc/asound.conf", 0o644),
    (
        "pipewire/10-headless-zones.conf",
        "/etc/pipewire/pipewire.conf.d/10-headless-zones.conf",
        0o644,
    ),
    (
        "wireplumber/50-headless.conf",
        "/etc/wireplumber/wireplumber.conf.d/50-headless.conf",
        0o644,
    ),
    ("usr/bin/configure-roc-receivers", "/usr/bin/configure-roc-receivers", 0o755),
    ("init.d/pipewire-system", "/etc/init.d/pipewire-system", 0o755),
    ("init.d/wireplumber-system", "/etc/init.d/wireplumber-system", 0o755),
    ("init.d/roc-receivers", "/etc/init.d/roc-receivers", 0o755),
    ("init.d/sendspin", "/etc/init.d/sendspin", 0o755),
    ("usr/bin/monitor-usb-dac", "/usr/bin/monitor-usb-dac", 0o755),
    ("init.d/monitor-usb-dac", "/etc/init.d/monitor-usb-dac", 0o755),
)

SENDSPIN_PATH_TOKEN = "@@SENDSPIN_PATH@@"
SENDSPIN_CONF_TEMPLATE = "conf.d/sendspin.conf.template"
DASHBOARD_ZONES_PATH = "/etc/pi-dashboard-zones.json"
_SAFE_REMOTE_PATH = re.compile(r"^/[A-Za-z0-9_./+-]+$")


def render_system_file(text: str, substitutions: dict[str, str]) -> str:
    """Replace ``@@TOKEN@@`` placeholders and refuse to ship an unresolved one."""
    for key, value in substitutions.items():
        text = text.replace(f"@@{key}@@", value)
    if "@@" in text:
        raise pc.PiError("Unresolved placeholder in receiver system file")
    return text


def read_system_file(relative_path: str) -> str:
    path = SYSTEM_DIR / relative_path
    if not path.exists():
        raise pc.PiError(f"Missing receiver system file: {path}")
    return path.read_text(encoding="utf-8")


def upload_system_files(client, sendspin_path: str) -> None:
    substitutions = {"SENDSPIN_PATH": sendspin_path}
    for relative_path, remote_path, mode in SYSTEM_FILES:
        content = render_system_file(read_system_file(relative_path), substitutions)
        pc.upload_text(
            client,
            content,
            remote_path,
            mode=mode,
            label=remote_path,
        )


def render_sendspin_conf(zone: Zone) -> str:
    template = read_system_file(SENDSPIN_CONF_TEMPLATE)
    return render_system_file(
        template,
        {
            "ZONE_NAME": zone.sendspin_name,
            "ZONE_MANUFACTURER": zone.manufacturer,
            "ZONE_AUDIO_DEVICE": zone.audio_device,
            "ZONE_PORT": str(zone.port),
            "ZONE_SETTINGS_DIR": zone.settings_dir,
        },
    )


def upload_zone_configs(client, zones: list[Zone]) -> None:
    for zone in zones:
        pc.upload_text(
            client,
            render_sendspin_conf(zone),
            f"/etc/conf.d/{zone.service}",
            label=f"/etc/conf.d/{zone.service}",
        )
    pc.upload_text(
        client,
        json.dumps(dashboard_payload(zones), indent=2) + "\n",
        DASHBOARD_ZONES_PATH,
        label=DASHBOARD_ZONES_PATH,
    )


def merge_roc_config(existing: dict, zones: list[Zone]) -> dict:
    """Update zone ports/nodes from zones.toml, preserving runtime tuning."""
    merged = dict(existing)
    for zone_id, defaults in roc_defaults(zones).items():
        current = merged.get(zone_id)
        if isinstance(current, dict):
            updated = dict(current)
            for key in ("source_port", "repair_port", "control_port", "target_node"):
                updated[key] = defaults[key]
            merged[zone_id] = updated
        else:
            merged[zone_id] = defaults
    return merged


def sync_roc_config(client, zones: list[Zone]) -> None:
    """Keep /etc/roc-receivers.json ports in sync without losing tuned latency/FEC."""
    _, raw, _ = pc.run(
        client,
        "cat /etc/roc-receivers.json 2>/dev/null",
        label="read /etc/roc-receivers.json",
        check=False,
        mutating=False,
    )
    if not raw.strip():
        existing: dict = {}
    else:
        try:
            existing = json.loads(raw)
        except json.JSONDecodeError as exc:
            print(
                f"WARN: /etc/roc-receivers.json is invalid ({exc}); leaving it alone",
                file=sys.stderr,
            )
            return
        if not isinstance(existing, dict):
            print(
                "WARN: /etc/roc-receivers.json is not an object; leaving it alone",
                file=sys.stderr,
            )
            return
    merged = merge_roc_config(existing, zones)
    if merged == existing:
        return
    pc.upload_text(
        client,
        json.dumps(merged, indent=2) + "\n",
        "/etc/roc-receivers.json",
        label="/etc/roc-receivers.json",
    )


def find_sendspin_path(client) -> str:
    _, out, _ = pc.run(
        client,
        "command -v sendspin",
        label="locate sendspin",
        check=False,
        mutating=False,
    )
    candidate = (out.splitlines() or ["/usr/bin/sendspin"])[0].strip()
    if not _SAFE_REMOTE_PATH.match(candidate):
        raise pc.PiError(f"Refusing an unexpected sendspin path: {candidate!r}")
    return candidate


def install_packages(client) -> None:
    pc.run(
        client,
        "rm -rf /root/.cache/pip && mount -o remount,size=650M / || true",
        label="free tmpfs space",
    )
    pc.run(
        client,
        "apk add --no-progress pipewire pipewire-alsa pipewire-tools "
        "wireplumber roc-toolkit-libs avahi",
        label="install PipeWire, ROC and Avahi",
        timeout=600,
    )


def fix_hosts_file(client) -> None:
    _, hostname, _ = pc.run(
        client, "cat /etc/hostname", check=False, mutating=False
    )
    _, hosts, _ = pc.run(
        client, "cat /etc/hosts", check=False, mutating=False
    )
    hostname = hostname.strip()
    if not hostname or not hosts or hostname in hosts:
        return
    updated = hosts.replace("127.0.0.1\t", f"127.0.0.1\t{hostname} ")
    pc.upload_text(client, updated, "/etc/hosts", label="add hostname to /etc/hosts")


def lbu_track(client, sendspin_path: str, zones: list[Zone]) -> None:
    paths = [
        sendspin_path,
        "/etc/init.d/pipewire-system",
        "/etc/init.d/wireplumber-system",
        "/etc/init.d/roc-receivers",
        "/etc/init.d/sendspin",
        "/etc/init.d/sendspin.boss",
        "/etc/init.d/sendspin.usb",
        "/etc/init.d/monitor-usb-dac",
        "/usr/bin/monitor-usb-dac",
        "/usr/bin/configure-roc-receivers",
        "/etc/sendspin",
        "/etc/asound.conf",
        "/etc/roc-receivers.json",
        "/etc/pipewire",
        "/etc/wireplumber",
        DASHBOARD_ZONES_PATH,
    ]
    paths.extend(f"/etc/conf.d/{zone.service}" for zone in zones)
    paths.extend(zone.settings_dir for zone in zones)
    for path in paths:
        pc.run(client, f"lbu add {shlex.quote(path)}", label=f"lbu add {path}")

    _, py_version, _ = pc.run(
        client,
        "python3 -c 'import sys; print(f\"{sys.version_info.major}.{sys.version_info.minor}\")'",
        check=False,
        mutating=False,
    )
    version = py_version.strip().splitlines()[0] if py_version.strip() else ""
    site_packages = (
        f"/usr/lib/python3.{version.split('.')[-1]}/site-packages"
        if version
        else "/usr/lib/python3.14/site-packages"
    )
    pc.run(client, f"lbu add {shlex.quote(site_packages)}",
           label=f"lbu add {site_packages}")


def report(client) -> None:
    for service in (
        "pipewire-system",
        "wireplumber-system",
        "roc-receivers",
        "sendspin.boss",
        "sendspin.usb",
        "monitor-usb-dac",
    ):
        pc.run(client, f"rc-service {service} status", label=f"{service} status",
               check=False, mutating=False)
    pc.run(
        client,
        "ps w | grep -E 'pipewire|wireplumber|sendspin|monitor-usb-dac'",
        label="matching processes",
        check=False,
        mutating=False,
    )


def deploy(client) -> None:
    zones = load_zones()
    install_packages(client)
    sendspin_path = find_sendspin_path(client)
    print(f"Sendspin path: {sendspin_path}")

    upload_system_files(client, sendspin_path)
    upload_zone_configs(client, zones)
    sync_roc_config(client, zones)
    pc.run(client, "rm -f /etc/pipewire/usb-sink.conf", label="drop legacy USB sink conf")
    for zone in zones:
        pc.run(client, f"mkdir -p {shlex.quote(zone.settings_dir)}",
               label=f"create {zone.settings_dir}")
    pc.run(client, "ln -sf /etc/init.d/sendspin /etc/init.d/sendspin.boss",
           label="link sendspin.boss")
    pc.run(client, "ln -sf /etc/init.d/sendspin /etc/init.d/sendspin.usb",
           label="link sendspin.usb")
    pc.run(client, "/usr/bin/configure-roc-receivers",
           label="generate roc-receivers.conf")

    for service in (
        "avahi-daemon",
        "pipewire-system",
        "wireplumber-system",
        "roc-receivers",
        "sendspin.boss",
        "sendspin.usb",
        "monitor-usb-dac",
    ):
        pc.run(client, f"rc-update add {service} default", label=f"enable {service}",
               check=False)

    fix_hosts_file(client)

    for command, label in (
        ("rc-service avahi-daemon restart", "restart avahi-daemon"),
        ("rc-service pipewire-system restart", "restart pipewire-system"),
        ("rc-service wireplumber-system restart", "restart wireplumber-system"),
        ("rc-service monitor-usb-dac restart", "restart monitor-usb-dac"),
        ("sleep 2", "wait for PipeWire"),
        ("rc-service roc-receivers restart", "restart roc-receivers"),
        ("rc-service sendspin.boss restart", "restart sendspin.boss"),
    ):
        pc.run(client, command, label=label)

    # The Apple DAC may be unplugged; monitor-usb-dac owns starting this service
    # when the card appears, so a restart failure here must not abort the deploy.
    pc.run(
        client,
        "rc-service sendspin.usb restart",
        label="restart sendspin.usb (optional; DAC may be unplugged)",
        check=False,
    )

    # Pick up a changed zone list. The dashboard may not be installed yet.
    pc.run(
        client,
        "rc-service pi-dashboard restart 2>/dev/null || true",
        label="refresh pi-dashboard zones",
        check=False,
    )

    lbu_track(client, sendspin_path, zones)
    pc.run(client, "env TMPDIR=/dev/shm lbu commit -d", label="lbu commit",
           timeout=600)
    report(client)
    print("\nReceiver deployment completed successfully!")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    pc.add_fleet_args(parser)
    args = parser.parse_args()

    try:
        cfg = pc.apply_fleet_args(pc.receiver_config(), args)
    except pc.PiError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    prompt = (
        f"Bootstrap the receiver at {cfg['user']}@{cfg['host']} "
        "(rewrites system config and commits the overlay)?"
    )
    if not (args.yes or args.dry_run) and not pc.confirm(prompt):
        print("Aborted.")
        return 1

    try:
        client = pc.connect(cfg)
    except pc.PiError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    try:
        deploy(client)
    except (pc.PiError, ZoneError) as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0
