#!/usr/bin/env python3
"""Deploy the BlueSpin ROC Source package to the Bluetooth source Pi.

Reads connection settings from source/deploy/secrets.env (see
source/deploy/secrets.env.example). Uploads source/ to the Pi, installs the
system configuration with scripts/install.sh, and reports service health.

    python -m fleet deploy source                # full deploy
    python -m fleet deploy source --dry-run      # show the remote mutations only
    python -m fleet deploy source --check-only   # skip upload/install, just report
    python -m fleet deploy source --env-file source/deploy/secrets.rasp-04.env
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

from .. import pi as pc
from ..zones import Zone, ZoneError, load_zones, source_presets

ROOT_DIR = Path(__file__).resolve().parents[2]
SOURCE_DIR = ROOT_DIR / "source"
UPLOAD_SUBDIRS = ("bluespin_pi", "scripts", "systemd")
UPLOAD_FILES = ("pyproject.toml", "README.md")


def build_bluespin_env(cfg: dict, zones: list[Zone]) -> dict[str, str]:
    """Merge operator env with the generated zone presets."""
    bluespin_env = dict(cfg["bluespin_env"])
    bluespin_env.setdefault("BLUESPIN_TARGET_ZONE", zones[0].id)
    bluespin_env["BLUESPIN_ZONE_PRESETS"] = json.dumps(
        source_presets(zones), separators=(",", ":")
    )
    return bluespin_env


def deploy(client, cfg: dict) -> None:
    user = cfg["user"]
    remote_base = f"/home/{user}/bluespin-pi"
    zones = load_zones()
    bluespin_env = build_bluespin_env(cfg, zones)
    env_text = "\n".join(f"{k}={v}" for k, v in bluespin_env.items()) + "\n"

    pc.run(
        client,
        f"rm -rf {shlex.quote(remote_base)} && mkdir -p {shlex.quote(remote_base)}",
        label=f"reset {remote_base}",
    )
    for sub in UPLOAD_SUBDIRS:
        pc.upload_tree(client, SOURCE_DIR / sub, f"{remote_base}/{sub}")
    for fname in UPLOAD_FILES:
        local = SOURCE_DIR / fname
        if local.exists():
            pc.upload_file(client, local, f"{remote_base}/{fname}")

    # Secrets land in a root-only file instead of a shell command line.
    pc.upload_text(client, env_text, f"{remote_base}/bluespin.env", mode=0o600)

    inner = " && ".join(
        [
            f"chmod +x {shlex.quote(remote_base + '/scripts/install.sh')}",
            "mkdir -p /etc/bluespin",
            f"install -m 0600 {shlex.quote(remote_base + '/bluespin.env')} /etc/bluespin/bluespin.env",
            f"bash {shlex.quote(remote_base + '/scripts/install.sh')}",
        ]
    )
    pc.run(
        client,
        pc.sudo(f"bash -c {shlex.quote(inner)}"),
        label="run scripts/install.sh",
        sudo_password=cfg.get("password"),
        timeout=1800,
    )


def report(client, cfg: dict) -> None:
    pwd = cfg.get("password")
    pc.run(client, "systemctl is-enabled bluespin bluetooth 2>&1",
           label="unit enablement", check=False, mutating=False)
    pc.run(client, pc.sudo("systemctl status bluespin --no-pager | head -n 20"),
           label="bluespin.service", sudo_password=pwd, check=False, mutating=False)
    pc.run(client, pc.sudo("journalctl -u bluespin -n 25 --no-pager -p warning"),
           label="recent warnings", sudo_password=pwd, check=False, mutating=False)
    # The service needs a few seconds to bind :8080 after a restart, so poll
    # instead of reporting a false "connection refused" on the happy path.
    pc.run(
        client,
        "for i in $(seq 1 20); do "
        "body=$(curl -fsS -m 2 http://127.0.0.1:8080/api/status 2>/dev/null) && "
        "{ printf '%s' \"$body\" | head -c 800; exit 0; }; sleep 1; "
        "done; echo 'API did not answer on :8080 within 20 s'; exit 1",
        label="local /api/status (retries 20 s)",
        check=False,
        mutating=False,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    pc.add_fleet_args(parser)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Source secrets env file (default: source/deploy/secrets.env)",
    )
    parser.add_argument("--check-only", action="store_true",
                        help="report service health without uploading or installing")
    return parser


def main() -> int:
    args = build_parser().parse_args()

    try:
        cfg = pc.apply_fleet_args(
            pc.source_config(args.env_file or pc.SOURCE_ENV), args
        )
    except pc.PiError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    prompt = (
        f"Deploy the BlueSpin source package to {cfg['user']}@{cfg['host']} "
        "(restarts bluetooth + bluespin, audio drops)?"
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
            deploy(client, cfg)
        if not args.dry_run:
            report(client, cfg)
        print("\nBlueSpin ROC Source deploy finished.")
    except (pc.PiError, ZoneError) as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
