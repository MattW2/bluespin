#!/usr/bin/env python3
"""From-scratch provisioning for the Alpine receiver Pi.

Phase 2 of the restructure moves the embedded OpenRC/PipeWire/ALSA files into
``receiver/system/``; until then this driver still writes them over SSH.

    python -m fleet deploy receiver             # full bootstrap
    python -m fleet deploy receiver --dry-run   # show mutations only
"""

from __future__ import annotations

import argparse
import sys

from .. import pi as pc


def run_ssh_command(client, command):
    """Legacy adapter: return (exit_status, stdout lines) without raising."""
    status, out, _ = pc.run(client, command, check=False)
    return status, out.splitlines() if out else []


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
        print("Connected successfully!")

        # 0. Ensure PipeWire + ROC + Avahi packages are installed (cached on SD card)
        print("\nEnsuring PipeWire, WirePlumber, ROC Toolkit, and Avahi are installed...")
        run_ssh_command(client, "rm -rf /root/.cache/pip && mount -o remount,size=650M / || true")
        run_ssh_command(client, "apk add --no-progress pipewire pipewire-alsa pipewire-tools wireplumber roc-toolkit-libs avahi")

        # 1. Locate sendspin binary
        print("\nLocating sendspin binary path...")
        _, lines = run_ssh_command(client, "which sendspin")
        sendspin_path = lines[0] if lines else "/usr/bin/sendspin"
        print(f"Sendspin path: {sendspin_path}")

        # 1a. Configure /etc/asound.conf for named PipeWire zone PCMs
        print("\nWriting /etc/asound.conf...")
        asound_conf = """pcm.zone_kitchen {
    type pipewire
    playback_node "alsa_output.boss"
    hint {
        show on
        description "Kitchen Media (Allo Boss DAC via PipeWire)"
    }
}

pcm.zone_deck {
    type pipewire
    playback_node "alsa_output.usb"
    hint {
        show on
        description "Deck Media (Apple USB-C DAC via PipeWire)"
    }
}
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/asound.conf\n{asound_conf}EOF")

        # 1b. Configure PipeWire and WirePlumber for headless dual-zone mixing
        print("\nWriting PipeWire & WirePlumber headless configurations...")
        run_ssh_command(client, "mkdir -p /etc/pipewire/pipewire.conf.d /etc/wireplumber/wireplumber.conf.d")

        pw_conf = """# Managed by deploy_services.py
context.properties = {
    default.clock.rate          = 48000
    default.clock.allowed-rates = [ 48000 ]
    default.clock.quantum       = 1024
    default.clock.min-quantum   = 512
    default.clock.max-quantum   = 2048
}

context.objects = [
    {
        factory = adapter
        args = {
            factory.name           = api.alsa.pcm.sink
            node.name              = "alsa_output.boss"
            node.description       = "Kitchen Media (Allo Boss DAC)"
            media.class            = "Audio/Sink"
            api.alsa.path          = "hw:CARD=BossDAC,DEV=0"
            audio.format           = "S32LE"
            audio.rate             = 48000
            audio.channels         = 2
            audio.position         = [ FL FR ]
            session.suspend-timeout-seconds = 0
            node.pause-on-idle     = false
        }
    }
]
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/pipewire/pipewire.conf.d/10-headless-zones.conf\n{pw_conf}EOF")

        wp_conf = """# Managed by deploy_services.py (headless stream policy without D-Bus/udev)
wireplumber.profiles = {
    main = {
        support.dbus          = disabled
        support.logind        = disabled
        monitor.alsa-udev     = disabled
        monitor.bluez         = disabled
        monitor.v4l2          = disabled
        monitor.libcamera     = disabled
    }
}
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/wireplumber/wireplumber.conf.d/50-headless.conf\n{wp_conf}EOF")
        run_ssh_command(client, "rm -f /etc/pipewire/usb-sink.conf")

        # 1c. ROC receiver config generator & initial /etc/roc-receivers.json
        print("\nWriting /usr/bin/configure-roc-receivers...")
        roc_gen_script = """#!/usr/bin/env python3
import json
import os

CFG_PATH = "/etc/roc-receivers.json"
OUT_PATH = "/etc/pipewire/roc-receivers.conf"

DEFAULT_CFG = {
    "kitchen": {
        "source_port": 10001,
        "repair_port": 10002,
        "control_port": 10003,
        "latency_ms": 100,
        "fec_code": "rs8m",
        "target_node": "alsa_output.boss",
    },
    "deck": {
        "source_port": 10011,
        "repair_port": 10012,
        "control_port": 10013,
        "latency_ms": 100,
        "fec_code": "rs8m",
        "target_node": "alsa_output.usb",
    },
}

def main():
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    if os.path.exists(CFG_PATH):
        try:
            with open(CFG_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            for k in ("kitchen", "deck"):
                if isinstance(loaded.get(k), dict):
                    cfg[k].update(loaded[k])
        except Exception:
            pass
    else:
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)

    modules = []
    for zone_id, z in cfg.items():
        fec = z.get("fec_code", "rs8m")
        if fec not in ("disable", "rs8m", "ldpc"):
            fec = "rs8m"
        lat = int(z.get("latency_ms", 60))
        modules.append(f'''  {{
    name = libpipewire-module-roc-source
    args = {{
      fec.code = "{fec}"
      local.ip = "0.0.0.0"
      local.source.port = {int(z["source_port"])}
      local.repair.port = {int(z["repair_port"])}
      local.control.port = {int(z["control_port"])}
      sess.latency.msec = {lat}
      roc.latency-tuner.backend = "niq"
      roc.latency-tuner.profile = "responsive"
      roc.resampler.backend = "speexdec"
      roc.resampler.profile = "medium"
      source.name = "roc_source.{zone_id}"
      source.props = {{
        node.name = "roc_source.{zone_id}"
        node.description = "ROC Receiver ({zone_id})"
        target.object = "{z["target_node"]}"
        audio.rate = 48000
        audio.channels = 2
        audio.position = [ FL FR ]
        node.autoconnect = true
        node.dont-reconnect = true
        node.pause-on-idle = false
      }}
    }}
  }}''')

    conf_text = (
        "# Auto-generated by /usr/bin/configure-roc-receivers\\n"
        "context.properties = {\\n"
        "  core.daemon = false\\n"
        "  core.name = roc-receivers\\n"
        "}\\n\\n"
        "context.spa-libs = {\\n"
        "  audio.convert.* = audioconvert/libspa-audioconvert\\n"
        "  support.*       = support/libspa-support\\n"
        "}\\n\\n"
        "context.modules = [\\n"
        "  { name = libpipewire-module-protocol-native }\\n"
        "  { name = libpipewire-module-client-node }\\n"
        "  { name = libpipewire-module-adapter }\\n"
        + "\\n".join(modules)
        + "\\n]\\n"
    )
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        f.write(conf_text)

if __name__ == "__main__":
    main()
"""
        run_ssh_command(client, f"cat << 'EOF' > /usr/bin/configure-roc-receivers\n{roc_gen_script}EOF")
        run_ssh_command(client, "chmod +x /usr/bin/configure-roc-receivers && /usr/bin/configure-roc-receivers")

        # 1d. OpenRC services for PipeWire, WirePlumber, and ROC Receivers
        pw_service = """#!/sbin/openrc-run

name="PipeWire System Audio Server"
description="Headless PipeWire audio mixer for multi-zone Sendspin + ROC"
supervisor="supervise-daemon"

command="/usr/bin/pipewire"
supervise_daemon_args="--nicelevel -15 --stdout /var/log/pipewire-system.log --stderr /var/log/pipewire-system.log"

depend() {
    need localmount
    after alsasound bootmisc
}

start_pre() {
    mkdir -p /run/pipewire
    chmod 0755 /run/pipewire
    export XDG_RUNTIME_DIR=/run/pipewire
    export PIPEWIRE_RUNTIME_DIR=/run/pipewire
    amixer -c 0 sset 'Digital' 100% unmute >/dev/null 2>&1 || true
    return 0
}
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/init.d/pipewire-system\n{pw_service}EOF")
        run_ssh_command(client, "chmod +x /etc/init.d/pipewire-system")

        wp_service = """#!/sbin/openrc-run

name="WirePlumber Session Manager"
description="Headless WirePlumber policy manager for PipeWire"
supervisor="supervise-daemon"

command="/usr/bin/wireplumber"
supervise_daemon_args="--stdout /var/log/wireplumber-system.log --stderr /var/log/wireplumber-system.log"

depend() {
    need pipewire-system
}

start_pre() {
    export XDG_RUNTIME_DIR=/run/pipewire
    export PIPEWIRE_RUNTIME_DIR=/run/pipewire
    local timeout=20
    while [ $timeout -gt 0 ]; do
        [ -S /run/pipewire/pipewire-0 ] && return 0
        sleep 0.5
        timeout=$((timeout - 1))
    done
    eerror "Timed out waiting for /run/pipewire/pipewire-0"
    return 1
}
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/init.d/wireplumber-system\n{wp_service}EOF")
        run_ssh_command(client, "chmod +x /etc/init.d/wireplumber-system")

        roc_service = """#!/sbin/openrc-run

name="PipeWire ROC Receivers"
description="Low-latency ROC network audio receivers for Kitchen & Deck zones"
supervisor="supervise-daemon"

command="/usr/bin/pipewire"
command_args="-c /etc/pipewire/roc-receivers.conf"
supervise_daemon_args="--stdout /var/log/roc-receivers.log --stderr /var/log/roc-receivers.log"

depend() {
    need net wireplumber-system
}

start_pre() {
    export XDG_RUNTIME_DIR=/run/pipewire
    export PIPEWIRE_RUNTIME_DIR=/run/pipewire
    /usr/bin/configure-roc-receivers
    local timeout=20
    while [ $timeout -gt 0 ]; do
        if ip route | grep -q default && [ -S /run/pipewire/pipewire-0 ]; then
            return 0
        fi
        sleep 1
        timeout=$((timeout - 1))
    done
    eerror "Timed out waiting for network and PipeWire socket"
    return 1
}
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/init.d/roc-receivers\n{roc_service}EOF")
        run_ssh_command(client, "chmod +x /etc/init.d/roc-receivers")

        service_script = f"""#!/sbin/openrc-run

name="Sendspin Daemon"
description="Sendspin multi-room audio client instance ($RC_SVCNAME)"

supervisor="supervise-daemon"

# Load configuration if it exists
[ -f "/etc/conf.d/$RC_SVCNAME" ] && . "/etc/conf.d/$RC_SVCNAME"

# Command configuration
command="{sendspin_path}"
command_args="daemon --name \\"${{SENDSPIN_NAME:-$RC_SVCNAME}}\\" ${{SENDSPIN_MANUFACTURER:+--manufacturer \\"${{SENDSPIN_MANUFACTURER}}\\"}} ${{SENDSPIN_ARGS}}"

# Log files for supervision
supervise_daemon_args="--stdout /var/log/$RC_SVCNAME.log --stderr /var/log/$RC_SVCNAME.log"

depend() {{
    need net wireplumber-system
    after alsasound
}}

start_pre() {{
    export XDG_RUNTIME_DIR=/run/pipewire
    export PIPEWIRE_RUNTIME_DIR=/run/pipewire
    # Ensure network interface has an IP and default route before starting daemon
    # This prevents aiosendspin from falling back to advertising 127.0.0.1 on boot
    local timeout=300
    while [ $timeout -gt 0 ]; do
        if ip route | grep -q default; then
            if python3 -c 'from aiosendspin.util import get_local_ip; import sys; sys.exit(0 if get_local_ip() else 1)' >/dev/null 2>&1; then
                return 0
            fi
        fi
        sleep 1
        timeout=$((timeout - 1))
    done
    eerror "Timed out waiting for network connectivity and IP address"
    return 1
}}
"""
        # Upload service script
        print("\nWriting OpenRC service script to /etc/init.d/sendspin...")
        # Escape single quotes and write
        run_ssh_command(client, f"cat << 'EOF' > /etc/init.d/sendspin\n{service_script}\nEOF")
        run_ssh_command(client, "chmod +x /etc/init.d/sendspin")

        # 3. Write configurations for both instances in /etc/conf.d/
        print("\nWriting configurations in /etc/conf.d/...")
        run_ssh_command(client, "mkdir -p /etc/sendspin/boss /etc/sendspin/usb")

        # Instance 1: Allo Boss DAC via PipeWire zone_kitchen
        boss_conf = """SENDSPIN_NAME="Kitchen Media Pi"
SENDSPIN_MANUFACTURER="Matt W"
SENDSPIN_ARGS="--audio-device zone_kitchen --port 8927 --settings-dir /etc/sendspin/boss"
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/conf.d/sendspin.boss\n{boss_conf}\nEOF")

        # Instance 2: USB DAC via PipeWire zone_deck
        usb_conf = """SENDSPIN_NAME="Deck Media Pi"
SENDSPIN_MANUFACTURER="Matt W"
SENDSPIN_ARGS="--audio-device zone_deck --port 8928 --settings-dir /etc/sendspin/usb"
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/conf.d/sendspin.usb\n{usb_conf}\nEOF")

        # 4. Create symlinks for OpenRC multiplexing
        print("\nCreating OpenRC service symlinks...")
        run_ssh_command(client, "ln -sf /etc/init.d/sendspin /etc/init.d/sendspin.boss")
        run_ssh_command(client, "ln -sf /etc/init.d/sendspin /etc/init.d/sendspin.usb")

        # 4a. Write USB DAC monitoring script (creates/destroys alsa_output.usb PipeWire sink + starts/stops sendspin.usb)
        print("\nWriting USB DAC monitoring script to /usr/bin/monitor-usb-dac...")
        monitor_script = """#!/bin/sh
USB_CONF="/etc/pipewire/pipewire.conf.d/20-usb-dac.conf"
WAS_CONNECTED=-1

write_usb_conf() {
    amixer -c 1 sset 'Headphone' 100% unmute >/dev/null 2>&1 || true
    if [ ! -f "$USB_CONF" ]; then
        cat << 'USBEof' > "$USB_CONF"
context.objects = [
    {
        factory = adapter
        args = {
            factory.name           = api.alsa.pcm.sink
            node.name              = "alsa_output.usb"
            node.description       = "Deck Media (Apple USB-C DAC)"
            media.class            = "Audio/Sink"
            api.alsa.path          = "hw:CARD=A,DEV=0"
            audio.format           = "S24LE"
            audio.rate             = 48000
            audio.channels         = 2
            audio.position         = [ FL FR ]
            session.suspend-timeout-seconds = 0
            node.pause-on-idle     = false
        }
    }
]
USBEof
        return 0
    fi
    return 1
}

remove_usb_conf() {
    if [ -f "$USB_CONF" ]; then
        rm -f "$USB_CONF"
        return 0
    fi
    return 1
}

while true; do
    if [ -d "/proc/asound/card1" ]; then
        IS_CONNECTED=1
    else
        IS_CONNECTED=0
    fi

    if [ $IS_CONNECTED -ne $WAS_CONNECTED ]; then
        if [ $IS_CONNECTED -eq 1 ]; then
            echo "$(date): USB DAC connected. Enabling PipeWire USB sink and starting sendspin.usb..."
            if write_usb_conf; then
                rc-service pipewire-system restart >/dev/null 2>&1 || true
                sleep 1
                rc-service wireplumber-system restart >/dev/null 2>&1 || true
                sleep 1
                rc-service roc-receivers restart >/dev/null 2>&1 || true
                rc-service sendspin.boss restart >/dev/null 2>&1 || true
            fi
            rc-service sendspin.usb start >/dev/null 2>&1 || true
        else
            echo "$(date): USB DAC disconnected. Stopping sendspin.usb and disabling PipeWire USB sink..."
            rc-service sendspin.usb stop >/dev/null 2>&1 || true
            if remove_usb_conf; then
                rc-service pipewire-system restart >/dev/null 2>&1 || true
                sleep 1
                rc-service wireplumber-system restart >/dev/null 2>&1 || true
                sleep 1
                rc-service roc-receivers restart >/dev/null 2>&1 || true
                rc-service sendspin.boss restart >/dev/null 2>&1 || true
            fi
        fi
        WAS_CONNECTED=$IS_CONNECTED
    fi

    sleep 2
done
"""
        run_ssh_command(client, f"cat << 'EOF' > /usr/bin/monitor-usb-dac\n{monitor_script}\nEOF")
        run_ssh_command(client, "chmod +x /usr/bin/monitor-usb-dac")

        # 4b. Write USB DAC monitor service script
        print("\nWriting USB DAC monitor OpenRC script to /etc/init.d/monitor-usb-dac...")
        monitor_service = """#!/sbin/openrc-run

name="USB DAC Connection Monitor"
description="Starts/stops sendspin.usb service based on physical card presence"
supervisor="supervise-daemon"

command="/usr/bin/monitor-usb-dac"
supervise_daemon_args="--stdout /var/log/monitor-usb-dac.log --stderr /var/log/monitor-usb-dac.log"

depend() {
    need localmount
    after bootmisc
}
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/init.d/monitor-usb-dac\n{monitor_service}\nEOF")
        run_ssh_command(client, "chmod +x /etc/init.d/monitor-usb-dac")

        # 5. Add services to start at boot (rc-update)...
        print("\nAdding services to start at boot (rc-update)...")
        run_ssh_command(client, "rc-update add avahi-daemon default")
        run_ssh_command(client, "rc-update add pipewire-system default")
        run_ssh_command(client, "rc-update add wireplumber-system default")
        run_ssh_command(client, "rc-update add roc-receivers default")
        run_ssh_command(client, "rc-update add sendspin.boss default")
        run_ssh_command(client, "rc-update add sendspin.usb default")
        run_ssh_command(client, "rc-update add monitor-usb-dac default")

        # 5a. Ensure hostname is resolvable in /etc/hosts
        print("\nEnsuring hostname is resolvable in /etc/hosts...")
        sftp = client.open_sftp()
        try:
            with sftp.open("/etc/hostname", "r") as f:
                hostname = f.read().decode().strip()
            with sftp.open("/etc/hosts", "r") as f:
                hosts = f.read().decode()
            if hostname and hostname not in hosts:
                new_hosts = hosts.replace("127.0.0.1\t", f"127.0.0.1\t{hostname} ")
                with sftp.open("/etc/hosts", "w") as f:
                    f.write(new_hosts.encode())
                print(f"Added {hostname} to /etc/hosts")
            else:
                print(f"Hostname {hostname} already present in /etc/hosts")
        except Exception as e:
            print(f"Error checking /etc/hosts: {e}")
        finally:
            sftp.close()

        # 6. Start the services in dependency order
        print("\nStarting Avahi, PipeWire, ROC, and Sendspin services...")
        run_ssh_command(client, "rc-service avahi-daemon restart")
        run_ssh_command(client, "rc-service pipewire-system restart")
        run_ssh_command(client, "rc-service wireplumber-system restart")
        run_ssh_command(client, "rc-service monitor-usb-dac restart")
        run_ssh_command(client, "sleep 2")
        run_ssh_command(client, "rc-service roc-receivers restart")
        run_ssh_command(client, "rc-service sendspin.boss restart")
        run_ssh_command(client, "rc-service sendspin.usb restart")

        # 7. Add pip libraries, binary, PipeWire/ROC configs, and init scripts to Alpine LBU backup protection
        print("\nAdding Python packages, binaries, PipeWire/ROC configs, and init.d scripts to LBU protect list...")
        run_ssh_command(client, f"lbu add {sendspin_path}")
        # /etc/init.d/ is excluded by default in Alpine, so we must add our scripts explicitly
        run_ssh_command(client, "lbu add /etc/init.d/pipewire-system")
        run_ssh_command(client, "lbu add /etc/init.d/wireplumber-system")
        run_ssh_command(client, "lbu add /etc/init.d/roc-receivers")
        run_ssh_command(client, "lbu add /etc/init.d/sendspin")
        run_ssh_command(client, "lbu add /etc/init.d/sendspin.boss")
        run_ssh_command(client, "lbu add /etc/init.d/sendspin.usb")
        run_ssh_command(client, "lbu add /usr/bin/monitor-usb-dac")
        run_ssh_command(client, "lbu add /usr/bin/configure-roc-receivers")
        run_ssh_command(client, "lbu add /etc/init.d/monitor-usb-dac")
        run_ssh_command(client, "lbu add /etc/sendspin")
        run_ssh_command(client, "lbu add /etc/asound.conf")
        run_ssh_command(client, "lbu add /etc/roc-receivers.json")
        run_ssh_command(client, "lbu add /etc/pipewire")
        run_ssh_command(client, "lbu add /etc/wireplumber")
        # Find Python site-packages directory dynamically
        _, py_version_lines = run_ssh_command(client, "python3 -c 'import sys; print(f\"{sys.version_info.major}.{sys.version_info.minor}\")'")
        if py_version_lines:
            py_ver = py_version_lines[0]
            site_pkgs_path = f"/usr/lib/python3.{py_ver.split('.')[-1]}/site-packages"
            run_ssh_command(client, f"lbu add {site_pkgs_path}")
        else:
            run_ssh_command(client, "lbu add /usr/lib/python3.14/site-packages")

        # 8. Commit overlay changes to the boot media
        print("\nCommitting changes to RAM overlay (lbu commit)...")
        run_ssh_command(client, "TMPDIR=/dev/shm lbu commit -d")

        # 9. Verify running processes
        print("\nVerifying running PipeWire, ROC, and Sendspin services...")
        run_ssh_command(client, "rc-service pipewire-system status")
        run_ssh_command(client, "rc-service wireplumber-system status")
        run_ssh_command(client, "rc-service roc-receivers status")
        run_ssh_command(client, "rc-service sendspin.boss status")
        run_ssh_command(client, "rc-service sendspin.usb status")
        run_ssh_command(client, "rc-service monitor-usb-dac status")
        run_ssh_command(client, "ps w | grep -E 'pipewire|wireplumber|sendspin|monitor-usb-dac'")

        print("\nDeployment completed successfully!")

    finally:
        client.close()
        print("SSH connection closed.")
    return 0
