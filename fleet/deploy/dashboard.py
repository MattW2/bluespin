#!/usr/bin/env python3
"""Deploy the receiver dashboard as the `pi-dashboard` OpenRC service.

Reads connection settings from secrets.json (PI_IP / PI_USERNAME / PI_PASSWORD,
optionally PI_SSH_KEY). The script and its template land over SFTP rather than
shell heredocs, every remote step is checked, and nothing is written without the
host key being pinned.

    python -m fleet deploy dashboard             # deploy + lbu commit
    python -m fleet deploy dashboard --dry-run   # show what would change
    python -m fleet deploy dashboard --check-only
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
import time
import urllib.request
from pathlib import Path

from .. import pi as pc

ROOT_DIR = Path(__file__).resolve().parents[2]
RECEIVER_DIR = ROOT_DIR / "receiver"
SYSTEM_DIR = RECEIVER_DIR / "system"
LOCAL_DASHBOARD = RECEIVER_DIR / "dashboard_server.py"
LOCAL_TEMPLATE = RECEIVER_DIR / "templates" / "dashboard.html"
REMOTE_TEMPLATE = "/usr/share/pi-dashboard/dashboard.html"


def read_system_file(relative_path: str) -> str:
    path = SYSTEM_DIR / relative_path
    if not path.exists():
        raise pc.PiError(f"Missing receiver system file: {path}")
    return path.read_text(encoding="utf-8")


def verify_http(host: str, port: str) -> None:
    """Read the dashboard from the LAN, the same way a browser does."""
    url = f"http://{host}:{port}/api/status"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - report, don't crash a finished deploy
        print(f"WARN: could not reach {url}: {exc}", file=sys.stderr)
        return
    system = data.get("system", {})
    zones = data.get("zones", [])
    services = data.get("services", [])
    down = [s["service"] for s in services if s.get("status") not in ("started",)]
    print(f"\n--- GET {url}")
    print(
        f"OK: {system.get('hostname')} "
        f"(Sendspin {system.get('sendspin_version')}) "
        f"zones: {[z.get('id') for z in zones]} "
        f"roc: {(data.get('roc') or {}).get('service_status')}"
    )
    print(f"services not started: {down or 'none'}")
    for zone in zones:
        mixer = zone.get("mixer") or {}
        percent = mixer.get("percent")
        alsa = zone.get("alsa") or {}
        print(
            f"  {zone.get('id')}: {zone.get('service_status')} "
            f"alsa={alsa.get('state')} @ {alsa.get('pcm') or 'n/a'} "
            f"mixer={percent if percent is not None else 'n/a'}"
            f"{'% (muted)' if mixer.get('muted') else '%'} "
            f"code={zone.get('latest_pairing_code') or '-'}"
        )


def health_ok(client, port: str, attempts: int = 10) -> bool:
    """Poll the on-device health endpoint until the restarted service answers."""
    for _ in range(attempts):
        rc, out, _ = pc.run(
            client,
            f"wget -qO- -T 2 http://127.0.0.1:{port}/api/health",
            mute=True,
            check=False,
            mutating=False,
        )
        if rc == 0 and '"ok": true' in out:
            return True
        time.sleep(1.0)
    return False


def deploy(client, cfg: dict, port: str) -> None:
    conf = f'DASHBOARD_HOST="0.0.0.0"\nDASHBOARD_PORT="{port}"\n'

    if not LOCAL_DASHBOARD.exists():
        raise pc.PiError(f"{LOCAL_DASHBOARD} not found")
    if not LOCAL_TEMPLATE.exists():
        raise pc.PiError(f"{LOCAL_TEMPLATE} not found")

    # Parse before uploading: a truncated or mistyped file must never replace a
    # working dashboard on a headless Pi.
    source = LOCAL_DASHBOARD.read_text(encoding="utf-8")
    try:
        compile(source, str(LOCAL_DASHBOARD), "exec")
    except SyntaxError as exc:
        raise pc.PiError(f"{LOCAL_DASHBOARD} does not compile: {exc}") from exc

    pc.run(client, "cp -f /usr/bin/pi-dashboard /usr/bin/pi-dashboard.prev 2>/dev/null || true",
           label="keep previous dashboard for rollback", check=False, mutating=False)
    pc.upload_file(client, LOCAL_DASHBOARD, "/usr/bin/pi-dashboard", mode=0o755)
    pc.upload_file(client, LOCAL_TEMPLATE, REMOTE_TEMPLATE, mode=0o644)
    pc.upload_text(client, conf, "/etc/conf.d/pi-dashboard", label="conf.d/pi-dashboard")
    pc.upload_text(
        client, read_system_file("init.d/pi-dashboard"), "/etc/init.d/pi-dashboard",
        mode=0o755, label="init.d/pi-dashboard",
    )
    # Belt and braces: verify the copy that actually landed on the Pi parses.
    rc, out, err = pc.run(
        client,
        "python3 -c \"import ast,sys;ast.parse(open('/usr/bin/pi-dashboard').read())\"",
        label="syntax-check /usr/bin/pi-dashboard",
        check=False,
        timeout=60,
    )
    if rc != 0:
        raise pc.PiError(f"/usr/bin/pi-dashboard failed its syntax check: {err or out}")
    pc.run(client, f"test -r {shlex.quote(REMOTE_TEMPLATE)}",
           label=f"template readable at {REMOTE_TEMPLATE}")

    pc.run(client, "rc-update add pi-dashboard default", label="enable at boot",
           check=False)
    # Truncate so the dashboard's log tail starts fresh on this deploy.
    pc.run(client, ": > /var/log/pi-dashboard.log", label="clear dashboard log")
    pc.run(client, "rc-service pi-dashboard restart", label="restart pi-dashboard")

    if not health_ok(client, port):
        pc.run(client, "tail -n 30 /var/log/pi-dashboard.log 2>/dev/null",
               label="failed start log", check=False, mutating=False)
        rc, _, _ = pc.run(
            client,
            "test -x /usr/bin/pi-dashboard.prev && "
            "mv -f /usr/bin/pi-dashboard.prev /usr/bin/pi-dashboard && "
            "rc-service pi-dashboard restart",
            label="roll back to the previous dashboard",
            check=False,
        )
        if rc == 0:
            raise pc.PiError("/api/health never came up; rolled back to the previous build")
        raise pc.PiError(
            "/api/health never came up and the rollback failed - fix it over SSH"
        )
    pc.run(client, "rm -f /usr/bin/pi-dashboard.prev",
           label="drop the rollback copy", check=False, mutating=False)

    for path in (
        "/usr/bin/pi-dashboard",
        "/usr/share/pi-dashboard",
        "/usr/share/pi-dashboard/dashboard.html",
        "/etc/init.d/pi-dashboard",
        "/etc/conf.d/pi-dashboard",
    ):
        pc.run(client, f"lbu add {shlex.quote(path)}", label=f"lbu add {path}")
    pc.run(client, "env TMPDIR=/dev/shm lbu commit -d", label="lbu commit")


def deploy_log_cap(client) -> None:
    """Install the 15-minute log cap so the tmpfs root cannot fill up."""
    pc.upload_text(
        client, read_system_file("crond/cap-audio-logs"),
        "/etc/periodic/15min/cap-audio-logs", mode=0o755,
        label="periodic/cap-audio-logs",
    )
    pc.run(client, "rc-update add crond default", label="enable crond at boot", check=False)
    pc.run(client, "rc-service crond status", label="crond status", check=False,
           mutating=False)
    pc.run(client, "/etc/periodic/15min/cap-audio-logs", label="run the log cap once")
    pc.run(client, "du -k /var/log/*.log 2>/dev/null | sort -n | tail -5",
           label="log sizes after cap", check=False, mutating=False)
    pc.run(client, "lbu add /etc/periodic/15min/cap-audio-logs",
           label="lbu add cap-audio-logs")
    pc.run(client, "env TMPDIR=/dev/shm lbu commit -d", label="lbu commit (log cap)")


def report(client, cfg: dict, port: str) -> None:
    pc.run(client, "rc-service pi-dashboard status", label="service status",
           check=False, mutating=False)
    pc.run(client, f"wget -qO- http://127.0.0.1:{port}/api/health",
           label=f"GET http://127.0.0.1:{port}/api/health (on-device)",
           check=False, mutating=False)
    pc.run(client, "tail -n 15 /var/log/pi-dashboard.log 2>/dev/null",
           label="dashboard log tail", check=False, mutating=False)
    verify_http(cfg["host"], port)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    pc.add_fleet_args(parser)
    parser.add_argument("--check-only", action="store_true",
                        help="report status without uploading or restarting")
    args = parser.parse_args()

    try:
        cfg = pc.apply_fleet_args(pc.receiver_config(), args)
    except pc.PiError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    port = str(cfg["raw"].get("DASHBOARD_PORT", 80))

    prompt = (
        f"Deploy the dashboard to {cfg['user']}@{cfg['host']} "
        "(restarts pi-dashboard and commits the overlay)?"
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
            deploy(client, cfg, port)
            deploy_log_cap(client)
        if not args.dry_run:
            report(client, cfg, port)
            url = f"http://{cfg['host']}" + ("" if port == "80" else f":{port}")
            print(f"\nDashboard deployed! Open: {url}")
    except pc.PiError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
