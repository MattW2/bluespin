"""Install and configure the Beszel agent on the Alpine receiver Pi.

    python -m fleet deploy beszel              # install/update + lbu commit
    python -m fleet deploy beszel --dry-run    # show mutations only
    python -m fleet deploy beszel --check-only # report status only
"""

from __future__ import annotations

import argparse
import sys

from .. import pi as pc

AGENT_URL = (
    "https://github.com/henrygd/beszel/releases/latest/download/"
    "beszel-agent_linux_armv7.tar.gz"
)

INIT_SCRIPT = """#!/sbin/openrc-run

name="Beszel Agent"
description="Lightweight system monitoring agent"
supervisor="supervise-daemon"

# Load configuration if it exists
[ -f "/etc/conf.d/$RC_SVCNAME" ] && . "/etc/conf.d/$RC_SVCNAME"

command="/usr/bin/beszel-agent"
supervise_daemon_args="--stdout /var/log/beszel-agent.log --stderr /var/log/beszel-agent.log"

depend() {
    need net
    after sendspin
}

start_pre() {
    # Export configuration variables so the supervised daemon inherits them
    [ -n "$PORT" ] && export PORT
    [ -n "$KEY" ] && export KEY
    [ -n "$HUB_URL" ] && export HUB_URL
    [ -n "$TOKEN" ] && export TOKEN
    [ -n "$EXTRA_FILESYSTEMS" ] && export EXTRA_FILESYSTEMS
    [ -n "$FILESYSTEM" ] && export FILESYSTEM
    [ -n "$LOG_LEVEL" ] && export LOG_LEVEL

    # Validate that at least one mode is configured
    if [ -z "$KEY" ] && { [ -z "$HUB_URL" ] || [ -z "$TOKEN" ]; }; then
        eerror "Beszel Agent is not yet configured!"
        eerror "Please set KEY (for pull mode) or HUB_URL and TOKEN (for push mode) in /etc/conf.d/$RC_SVCNAME"
        return 1
    fi
    return 0
}
"""

CONF_TEMPLATE = """# Beszel Agent Configuration (/etc/conf.d/beszel-agent)
#
# MODE 1: Push Mode (Agent connects outbound to Beszel Hub - recommended)
# ----------------------------------------------------------------------
HUB_URL="{hub_url}"
TOKEN="{token}"

# MODE 2: Pull Mode (Hub connects to Agent on PORT)
# -------------------------------------------------
PORT="{port}"
KEY="{key}"

# Optional Settings
# -----------------
# Extra filesystems to monitor (monitoring the SD card boot/storage partition):
EXTRA_FILESYSTEMS="/media/mmcblk0p1"
# LOG_LEVEL="info"
"""


def render_conf(raw: dict) -> str:
    return CONF_TEMPLATE.format(
        hub_url=raw.get("BESZEL_HUB_URL", ""),
        token=raw.get("BESZEL_TOKEN", ""),
        port=raw.get("BESZEL_PORT", "45876"),
        key=raw.get("BESZEL_KEY", ""),
    )


def existing_conf(client) -> str:
    _, out, _ = pc.run(
        client,
        "cat /etc/conf.d/beszel-agent 2>/dev/null",
        label="read /etc/conf.d/beszel-agent",
        check=False,
        mutating=False,
    )
    return out


def deploy(client, raw: dict) -> None:
    pc.run(
        client,
        f"wget -qO- {AGENT_URL} | tar -xz -C /usr/bin/ beszel-agent "
        "&& chmod +x /usr/bin/beszel-agent",
        label="install beszel-agent",
        timeout=300,
    )
    pc.run(client, "/usr/bin/beszel-agent -v", label="beszel-agent version",
           mutating=False)

    pc.upload_text(
        client, INIT_SCRIPT, "/etc/init.d/beszel-agent", mode=0o755,
        label="init.d/beszel-agent",
    )

    current = existing_conf(client)
    desired = render_conf(raw)
    has_local_config = bool(raw.get("BESZEL_HUB_URL") or raw.get("BESZEL_KEY"))
    has_custom_remote = bool(current) and (
        'HUB_URL="http' in current or 'KEY="ssh-' in current
    )
    if has_local_config or not has_custom_remote:
        pc.upload_text(
            client, desired, "/etc/conf.d/beszel-agent", mode=0o600,
            label="conf.d/beszel-agent",
        )
    else:
        print("\nPreserving the existing custom /etc/conf.d/beszel-agent")

    pc.run(client, "rc-update add beszel-agent default", label="enable at boot",
           check=False)
    for path in ("/usr/bin/beszel-agent", "/etc/init.d/beszel-agent",
                 "/etc/conf.d/beszel-agent"):
        pc.run(client, f"lbu add {path}", label=f"lbu add {path}")
    pc.run(client, "mkdir -p /var/lib/beszel-agent", label="data directory")
    pc.run(client, "lbu add /var/lib/beszel-agent", label="lbu add data directory")
    pc.run(client, "env TMPDIR=/dev/shm lbu commit -d", label="lbu commit")
    pc.run(client, "rc-service beszel-agent restart", label="restart beszel-agent")


def report(client) -> None:
    pc.run(client, "rc-service beszel-agent status", label="service status",
           check=False, mutating=False)
    pc.run(client, "tail -n 10 /var/log/beszel-agent.log 2>/dev/null",
           label="agent log tail", check=False, mutating=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    pc.add_fleet_args(parser)
    parser.add_argument("--check-only", action="store_true",
                        help="report status without installing or restarting")
    args = parser.parse_args()

    try:
        cfg = pc.apply_fleet_args(pc.receiver_config(), args)
    except pc.PiError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    prompt = (
        f"Install/update the Beszel agent on {cfg['user']}@{cfg['host']} "
        "(restarts the agent and commits the overlay)?"
    )
    if not (args.yes or args.dry_run or args.check_only) and not pc.confirm(prompt):
        print("Aborted.")
        return 1

    try:
        client = pc.connect(cfg)
    except pc.PiError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    try:
        if not args.check_only:
            deploy(client, cfg["raw"])
        if not args.dry_run:
            report(client)
    except pc.PiError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0
