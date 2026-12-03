#!/usr/bin/env python3
"""One diagnostic/maintenance CLI for the Sendspin Pi fleet.

Replaces the old one-off scripts (check_status, check_archive,
check_boss_details, inspect_*, list_devices, test_boss, cleanup_pi,
cleanup_loop_devices, rpi_setup).

    python doctor.py status                     receiver overview
    python doctor.py logs boss --lines 80        tail a service log
    python doctor.py ports                       listening sockets
    python doctor.py lbu                         overlay + apkovl contents
    python doctor.py audio                       ALSA/USB DAC state
    python doctor.py roc                         ROC receiver config + ports
    python doctor.py init                        init.d/conf.d/runlevel audit
    python doctor.py swap                        swap state (read-only)
    python doctor.py clean --swap                remove stale swapfiles (asks)
    python doctor.py clean --loops               detach stale loop devices (asks)
    python doctor.py restart beszel-agent        restart a service (asks)
    python doctor.py commit                      lbu commit -d (asks)
    python doctor.py source-status               Bluetooth source Pi overview
    python doctor.py source-logs --lines 80      source Pi journal tail

Everything except `clean`, `restart`, and `commit` is read-only.
Add --dry-run to those three to see what would run.
"""

from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path

from . import pi as pc

RECEIVER_SERVICES = [
    "sendspin.boss",
    "sendspin.usb",
    "pipewire-system",
    "wireplumber-system",
    "roc-receivers",
    "monitor-usb-dac",
    "beszel-agent",
    "avahi-daemon",
    "pi-dashboard",
]

RESTARTABLE = set(RECEIVER_SERVICES) | {"sshd", "ntpd"}

LOGS = {
    "boss": "/var/log/sendspin.boss.log",
    "usb": "/var/log/sendspin.usb.log",
    "dac": "/var/log/monitor-usb-dac.log",
    "roc": "/var/log/roc-receivers.log",
    "pipewire": "/var/log/pipewire-system.log",
    "wireplumber": "/var/log/wireplumber-system.log",
    "beszel": "/var/log/beszel-agent.log",
    "dashboard": "/var/log/pi-dashboard.log",
    "messages": "/var/log/messages",
}


def _services(client, names=RECEIVER_SERVICES) -> None:
    pc.run(
        client,
        "for s in " + " ".join(shlex.quote(s) for s in names) + "; do "
        "printf '%-22s %s\\n' \"$s\" \"$(rc-service \"$s\" status 2>&1 "
        "| grep -o 'status: [a-z]*' || echo 'no status')\"; done",
        label="service status",
        check=False,
        mutating=False,
    )


def cmd_status(client, args) -> None:
    pc.run(client, "uptime; uname -a; cat /etc/alpine-release 2>/dev/null",
           label="host", mutating=False)
    _services(client)
    pc.run(client, "ps w | grep -E 'sendspin|roc_recv|monitor-usb-dac' | grep -v grep",
           label="processes", check=False, mutating=False)
    pc.run(client, "free -m; df -m / /media/mmcblk0p1 2>/dev/null",
           label="memory + disks", mutating=False)
    pc.run(client, "tail -n 25 /var/log/sendspin.boss.log 2>/dev/null",
           label="sendspin.boss log (tail)", check=False, mutating=False)
    pc.run(client, "tail -n 25 /var/log/sendspin.usb.log 2>/dev/null",
           label="sendspin.usb log (tail)", check=False, mutating=False)
    pc.run(client, "cat /sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_total "
                   "2>/dev/null; vcgencmd get_throttled 2>/dev/null",
           label="throttling", check=False, mutating=False)


def cmd_logs(client, args) -> None:
    if args.name not in LOGS:
        print(f"Unknown log '{args.name}'. Choices: {', '.join(sorted(LOGS))}")
        return
    pc.run(client, f"tail -n {int(args.lines)} {shlex.quote(LOGS[args.name])}",
           label=f"tail {LOGS[args.name]}", check=False, mutating=False)


def cmd_ports(client, args) -> None:
    pc.run(client, "netstat -lntp 2>/dev/null || netstat -lnt",
           label="listening sockets", check=False, mutating=False)
    pc.run(client, "pid=$(pidof sendspin 2>/dev/null | awk '{print $1}'); "
                   "[ -n \"$pid\" ] && ls -l /proc/$pid/fd 2>/dev/null | grep socket | wc -l",
           label="sendspin socket fd count", check=False, mutating=False)


def cmd_lbu(client, args) -> None:
    pc.run(client, "lbu status", label="lbu status", check=False, mutating=False)
    pc.run(client, "ls -lh /media/mmcblk0p1/*.apkovl.tar.gz 2>/dev/null",
           label="apkovl files", check=False, mutating=False)
    pattern = args.pattern or "etc/init.d"
    pc.run(client, f"tar -tf /media/mmcblk0p1/*.apkovl.tar.gz 2>/dev/null | grep -E {shlex.quote(pattern)}",
           label=f"apkovl contents matching {pattern}", check=False, mutating=False)
    pc.run(client, "lbu list 2>/dev/null | head -n 80", label="lbu tracked files",
           check=False, mutating=False)
    pc.run(client, "cat /etc/lbu/exclude 2>/dev/null; echo '--- protected ---'; "
                   "cat /etc/apk/protected_list 2>/dev/null",
           label="lbu exclude/protected", check=False, mutating=False)


def cmd_apkovl(client, args) -> None:
    pattern = args.pattern or "sendspin|init.d|conf.d"
    pc.run(client, f"tar -tf /media/mmcblk0p1/*.apkovl.tar.gz 2>/dev/null | grep -E {shlex.quote(pattern)}",
           label=f"apkovl contents matching {pattern}", check=False, mutating=False)


def cmd_audio(client, args) -> None:
    pc.run(client, "cat /proc/asound/cards", label="sound cards", mutating=False)
    pc.run(client, "aplay -l 2>/dev/null", label="playback devices", check=False, mutating=False)
    pc.run(client, "lsusb", label="usb devices", check=False, mutating=False)
    pc.run(client, "for c in 0 1; do [ -d /proc/asound/card$c ] || continue; "
                   "echo \"card$c: $(sed -n 2p /proc/asound/card$c/id 2>/dev/null)\"; "
                   "amixer -c $c sget 'Digital' 2>/dev/null | tail -n 2; "
                   "amixer -c $c sget 'Headphone' 2>/dev/null | tail -n 2; done",
           label="mixer state", check=False, mutating=False)
    pc.run(client, "dmesg 2>/dev/null | grep -iE 'usb|audio|snd' | tail -n 30",
           label="recent audio kernel messages", check=False, mutating=False)


def cmd_roc(client, args) -> None:
    pc.run(client, "cat /etc/roc-receivers.json 2>/dev/null",
           label="roc receiver config", check=False, mutating=False)
    pc.run(client, "rc-service roc-receivers status 2>&1", label="roc-receivers service",
           check=False, mutating=False)
    pc.run(client, "for i in 0 1; do echo card$i: $(cat /proc/asound/card$i/id 2>/dev/null | sed -n 2p); done",
           label="alsa card names", check=False, mutating=False)
    pc.run(client, "netstat -lnup 2>/dev/null | grep -E '1000[0-9]|1001[0-9]'",
           label="roc udp ports", check=False, mutating=False)
    pc.run(client, "tail -n 30 /var/log/roc-receivers.log 2>/dev/null",
           label="roc-receivers log", check=False, mutating=False)


def cmd_init(client, args) -> None:
    pc.run(client, "ls -la /etc/init.d/sendspin* /etc/init.d/roc* /etc/init.d/pipewire* "
                   "/etc/init.d/wireplumber* /etc/init.d/pi-dashboard 2>/dev/null",
           label="init scripts", check=False, mutating=False)
    pc.run(client, "ls -la /etc/conf.d/sendspin* /etc/conf.d/beszel* /etc/conf.d/pi-dashboard 2>/dev/null",
           label="conf.d files", check=False, mutating=False)
    pc.run(client, "ls -la /etc/runlevels/default", label="default runlevel", mutating=False)
    pc.run(client, "rc-status default 2>&1", label="rc-status", check=False, mutating=False)
    pc.run(client, "python3 -c 'import sendspin; print(\"sendspin importable\")' 2>&1",
           label="python package check", check=False, mutating=False)


def cmd_swap(client, args) -> None:
    pc.run(client, "cat /proc/swaps", label="active swaps", mutating=False)
    pc.run(client, "losetup -a 2>/dev/null", label="loop devices", check=False, mutating=False)
    pc.run(client, "grep -i swap /etc/fstab 2>/dev/null || echo 'no swap entries in fstab'",
           label="fstab swap entries", check=False, mutating=False)
    pc.run(client, "find / -maxdepth 3 -name '*swapfile*' 2>/dev/null",
           label="swapfiles on disk", check=False, mutating=False)
    pc.run(client, "ls -la /media/mmcblk0p1 2>/dev/null", label="boot partition",
           check=False, mutating=False)


def _safe_swap_targets(entries: list[str]) -> tuple[list[str], list[str]]:
    """Split swap candidates into (removable files, skipped device/non-file paths).

    /proc/swaps lists block devices (zram, partitions) as well as files. Running
    `rm -f /dev/zram0` would delete a device node, so only plain files in normal
    filesystem locations are ever removed.
    """
    removable: list[str] = []
    skipped: list[str] = []
    for entry in entries:
        entry = entry.strip()
        if not entry.startswith("/"):
            continue
        if entry.startswith("/dev/") or entry in ("/proc", "/sys"):
            skipped.append(entry)
            continue
        removable.append(entry)
    return removable, skipped


def cmd_clean(client, args) -> None:
    """Safe replacements for the old cleanup_pi / cleanup_loop_devices scripts."""
    if args.swap:
        found = pc.run_lines(
            client,
            "awk 'NR>1 {print $1}' /proc/swaps 2>/dev/null; "
            "find / -maxdepth 3 -type f -name '*swapfile*' 2>/dev/null",
            label="swap targets",
            check=False,
            mutating=False,
        )
        targets, skipped = _safe_swap_targets(found)
        if skipped:
            print(f"Skipping device-backed swaps (never deleted): {skipped}")
        if not targets:
            print("Nothing swap-related to remove.")
        elif pc.confirm(
            f"Remove swap entries and swapfiles: {targets}? This edits /etc/fstab.",
            assume_yes=args.yes,
        ):
            pc.run(client, "cp -n /etc/fstab /etc/fstab.doctor-backup",
                   label="back up fstab (not overwriting an existing backup)")
            for target in targets:
                quoted = shlex.quote(target)
                pc.run(client, f"swapoff {quoted} 2>/dev/null", label=f"swapoff {target}",
                       check=False, mutating=True)
                pc.run(client, f"rm -f {quoted}", label=f"rm -f {target}",
                       check=False, mutating=True)
            # Only drop lines that actually declare swap, never any line merely
            # containing the word "swap".
            pc.run(
                client,
                "sed -i -E '/^[^#].*[[:space:]]swap[[:space:]]/d' /etc/fstab",
                label="remove swap mount lines from /etc/fstab",
            )
            pc.run(client, "cat /etc/fstab", label="fstab after edit", mutating=False)

    if args.loops:
        used = pc.run(client, "losetup -a 2>/dev/null", label="loop devices",
                      check=False, mutating=False)[1]
        stale = [
            line.split(":")[0]
            for line in used.splitlines()
            if "/media/mmcblk0p1" in line or "swap" in line.lower()
        ]
        if not stale:
            print("No loop devices pointing at the boot partition.")
        elif pc.confirm(f"Detach loop devices {stale}?", assume_yes=args.yes):
            for dev in stale:
                quoted = shlex.quote(dev)
                pc.run(client, f"swapoff {quoted} 2>/dev/null; losetup -d {quoted}",
                       label=f"detach {dev}", check=False, mutating=True)
            pc.run(client, "losetup -a", label="loop devices after", check=False,
                   mutating=False)

    if args.cache and pc.confirm(
        "Delete /media/mmcblk0p1/tmp and /media/mmcblk0p1/pip_cache?", assume_yes=args.yes
    ):
        pc.run(client, "rm -rf /media/mmcblk0p1/tmp /media/mmcblk0p1/pip_cache",
               label="clear SD-card build caches", mutating=True)

    if args.commit and pc.confirm("Persist the overlay with `lbu commit -d`?", assume_yes=args.yes):
        pc.run(client, "TMPDIR=/dev/shm lbu commit -d", label="lbu commit", mutating=True)


def cmd_restart(client, args) -> None:
    service = args.service
    if service not in RESTARTABLE:
        print(f"Refusing to restart '{service}'. Allowed: {', '.join(sorted(RESTARTABLE))}")
        return
    if not pc.confirm(f"Restart {service}? Live audio on that service will drop.",
                      assume_yes=args.yes):
        return
    pc.run(client, f"rc-service {shlex.quote(service)} restart",
           label=f"restart {service}", mutating=True)
    pc.run(client, f"rc-service {shlex.quote(service)} status",
           label=f"status {service}", check=False, mutating=False)


def cmd_commit(client, args) -> None:
    pc.run(client, "lbu status", label="uncommitted changes", check=False, mutating=False)
    if pc.confirm("Persist the overlay with `lbu commit -d`?", assume_yes=args.yes):
        pc.run(client, "TMPDIR=/dev/shm lbu commit -d", label="lbu commit", mutating=True)


def cmd_source_status(client, args) -> None:
    cfg = args.cfg
    pc.run(client, "hostnamectl 2>/dev/null | head -n 6; uptime", label="host",
           mutating=False)
    pc.run(client, pc.sudo("systemctl status bluespin --no-pager | head -n 25"),
           label="bluespin.service", sudo_password=cfg.get("password"),
           check=False, mutating=False)
    pc.run(client, "systemctl --user is-active pipewire.service wireplumber.service "
                   "pipewire-pulse.service 2>&1",
           label="user pipewire stack", check=False, mutating=False)
    pc.run(client, "pw-dump 2>/dev/null | grep -o '\"node.name\": \"[^\"]*\"' | sort -u",
           label="pipewire nodes", check=False, mutating=False)
    pc.run(client, "pw-link -l 2>/dev/null", label="pipewire links", check=False,
           mutating=False)
    pc.run(client, "bluetoothctl show 2>&1", label="adapter", check=False, mutating=False)
    pc.run(client, "for d in /sys/class/bluetooth/hci*; do [ -e \"$d/device\" ] || continue; "
                   "printf '%s -> ' \"$(basename \"$d\")\"; readlink -f \"$d/device\"; done",
           label="controllers (usb = dongle, serial/platform = onboard)",
           check=False, mutating=False)
    pc.run(client, "bluetoothctl devices Paired 2>&1", label="paired devices",
           check=False, mutating=False)
    pc.run(client, pc.sudo("journalctl -u bluespin -n 40 --no-pager -p warning"),
           label="bluespin warnings", sudo_password=cfg.get("password"),
           check=False, mutating=False)


def cmd_source_logs(client, args) -> None:
    cfg = args.cfg
    pc.run(client,
           pc.sudo(f"journalctl -u bluespin -n {int(args.lines)} --no-pager"),
           label="bluespin journal", sudo_password=cfg.get("password"),
           check=False, mutating=False)


def _add_source_env_arg(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    parser.add_argument(
        "--env-file",
        type=Path,
        default=argparse.SUPPRESS if suppress else None,
        help="Source secrets env file (default: source/deploy/secrets.env)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fleet doctor",
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    pc.add_fleet_args(parser)
    _add_source_env_arg(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    for name, func, help_text in (
        ("status", cmd_status, "receiver overview"),
        ("ports", cmd_ports, "listening sockets"),
        ("lbu", cmd_lbu, "overlay and apkovl audit"),
        ("init", cmd_init, "init.d / conf.d / runlevel audit"),
        ("audio", cmd_audio, "ALSA and USB DAC state"),
        ("roc", cmd_roc, "ROC receiver state"),
        ("swap", cmd_swap, "swap and loop device state"),
        ("source-status", cmd_source_status, "Bluetooth source Pi overview"),
    ):
        sp = sub.add_parser(name, help=help_text)
        if name == "source-status":
            _add_source_env_arg(sp, suppress=True)
        sp.set_defaults(func=func)

    sp = sub.add_parser("logs", help="tail a receiver service log")
    sp.add_argument("name", help=f"one of: {', '.join(sorted(LOGS))}")
    sp.add_argument("--lines", type=int, default=40)
    sp.set_defaults(func=cmd_logs)

    sp = sub.add_parser("apkovl", help="list apkovl archive contents")
    sp.add_argument("--pattern", default="sendspin|init.d|conf.d")
    sp.set_defaults(func=cmd_apkovl)

    sp = sub.add_parser("clean", help="remove stale swap/loop/cache artifacts (asks first)")
    sp.add_argument("--swap", action="store_true", help="swapoff + delete swapfiles")
    sp.add_argument("--loops", action="store_true", help="detach loop devices on the boot card")
    sp.add_argument("--cache", action="store_true", help="delete SD-card build caches")
    sp.add_argument("--commit", action="store_true", help="persist overlay afterwards")
    sp.set_defaults(func=cmd_clean)

    sp = sub.add_parser("restart", help="restart a receiver service (asks first)")
    sp.add_argument("service")
    sp.set_defaults(func=cmd_restart)

    sp = sub.add_parser("commit", help="lbu commit -d (asks first)")
    sp.set_defaults(func=cmd_commit)

    sp = sub.add_parser("source-logs", help="tail the source Pi journal")
    _add_source_env_arg(sp, suppress=True)
    sp.add_argument("--lines", type=int, default=60)
    sp.set_defaults(func=cmd_source_logs)

    return parser


def main() -> int:
    args = build_parser().parse_args()
    source_mode = args.command in ("source-status", "source-logs")
    try:
        if source_mode:
            cfg = pc.source_config(getattr(args, "env_file", None) or pc.SOURCE_ENV)
        else:
            cfg = pc.receiver_config()
        cfg = pc.apply_fleet_args(cfg, args)
        args.cfg = cfg
        client = pc.connect(cfg)
    except pc.PiError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    try:
        args.func(client, args)
    except pc.PiError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
