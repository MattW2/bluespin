"""Shared SSH/session helpers for the Raspberry Pi fleet scripts.

Every root-level script (deploy_*.py, doctor.py) uses this module instead of
carrying its own paramiko boilerplate. It provides:

* one credential loader covering both secret files (secrets.json for the
  receiver Pi, bt_source/deploy/secrets.env for the source Pi),
* TOFU host-key pinning (known_hosts file) instead of AutoAddPolicy,
* command execution with a timeout, captured exit status, and optional
  fail-fast,
* password entry over the stdin channel so secrets never appear in a command
  line, ``ps`` output, or the echoed command,
* SFTP file uploads with LF normalization (no heredoc shell interpolation),
* a global --dry-run switch that skips mutations.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import stat
import sys
import threading
from pathlib import Path
from typing import Any

try:
    import paramiko
except ImportError as exc:  # pragma: no cover - depends on the local venv
    print("Error: paramiko not installed. Run inside the project virtual environment.")
    raise SystemExit(1) from exc

ROOT_DIR = Path(__file__).resolve().parent
SECRETS_JSON = ROOT_DIR / "secrets.json"
SOURCE_ENV = ROOT_DIR / "bt_source" / "deploy" / "secrets.env"
KNOWN_HOSTS = ROOT_DIR / "known_hosts"

DEFAULT_COMMAND_TIMEOUT = 300.0

# Remote output is UTF-8 (systemctl draws a ● bullet) but a Windows console
# starts in cp1252, so printing it raises UnicodeEncodeError mid-report.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):  # redirected, closed, or already UTF-8
        pass


class PiError(RuntimeError):
    """Raised for remote command failures and configuration problems."""


# --------------------------------------------------------------------------- #
# Credentials
# --------------------------------------------------------------------------- #


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE file, ignoring comments and blank lines."""
    if not path.exists():
        return {}
    data: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip()] = value.strip()
    return data


def load_secrets_json(path: Path = SECRETS_JSON) -> dict[str, Any]:
    if not path.exists():
        raise PiError(
            f"Missing {path.name}. Copy the values documented in README.md into {path}."
        )
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PiError(f"{path.name} is not valid JSON: {exc}") from exc


def receiver_config(secrets_path: Path = SECRETS_JSON) -> dict[str, Any]:
    """Connection settings for the Alpine receiver Pi (192.168.1.17)."""
    secrets = load_secrets_json(secrets_path)
    host = os.environ.get("PI_IP") or secrets.get("PI_IP")
    if not host:
        raise PiError(f"No PI_IP defined in {secrets_path.name}")
    return {
        "role": "receiver",
        "host": host,
        "port": int(os.environ.get("PI_PORT") or secrets.get("PI_PORT") or 22),
        "user": os.environ.get("PI_USERNAME") or secrets.get("PI_USERNAME") or "root",
        "password": secrets.get("PI_PASSWORD") or None,
        "key_filename": secrets.get("PI_SSH_KEY") or None,
        "raw": secrets,
    }


def source_config(env_path: Path = SOURCE_ENV) -> dict[str, Any]:
    """Connection settings for the Debian Bluetooth source Pi (rasp-03)."""
    env = load_env_file(env_path)
    if not env:
        raise PiError(
            f"Missing {env_path}. Copy bt_source/deploy/secrets.env.example to secrets.env."
        )
    host = os.environ.get("BLUESPIN_PI_HOST") or env.get("PI_HOST")
    if not host:
        raise PiError(f"No PI_HOST defined in {env_path}")
    return {
        "role": "source",
        "host": host,
        "port": int(env.get("PI_PORT") or 22),
        "user": env.get("PI_USER") or "admin",
        "password": env.get("PI_PASSWORD") or None,
        "key_filename": env.get("PI_SSH_KEY") or None,
        "bluespin_env": {k: v for k, v in env.items() if k.startswith("BLUESPIN_")},
        "raw": env,
    }


# --------------------------------------------------------------------------- #
# Connection
# --------------------------------------------------------------------------- #


class _TofuPolicy(paramiko.MissingHostKeyPolicy):
    """Trust-on-first-use: record unknown keys in known_hosts, hard-fail on mismatch."""

    def __init__(self, store: Path = KNOWN_HOSTS, quiet: bool = False) -> None:
        self._store = store
        self._quiet = quiet

    def missing_host_key(self, client: paramiko.SSHClient, hostname: str, key: Any) -> None:
        fp = key.get_fingerprint()
        digest = ":".join(f"{b:02x}" for b in fp)
        # Also register in the live client so this session's later checks pass.
        client.get_host_keys().add(hostname, key.get_name(), key)
        self._store.parent.mkdir(parents=True, exist_ok=True)
        existing = self._store.read_text(encoding="utf-8") if self._store.exists() else ""
        prefix = existing.rstrip("\n") + "\n" if existing.strip() else ""
        line = f"{hostname} {key.get_name()} {key.get_base64()}"
        self._store.write_text(prefix + line + "\n", encoding="utf-8")
        if not self._quiet:
            print(
                f"[hostkey] First connection to {hostname} -> {key.get_name()} {digest}\n"
                f"[hostkey] Pinned in {self._store.name}. Verify this fingerprint "
                "out-of-band; later mismatches abort the connection.",
                file=sys.stderr,
            )


def connect(
    cfg: dict[str, Any],
    *,
    known_hosts: Path = KNOWN_HOSTS,
    timeout: float = 15.0,
    quiet: bool = False,
) -> paramiko.SSHClient:
    """Open a verified SSH session for a config dict from receiver_config()/source_config()."""
    client = paramiko.SSHClient()
    if known_hosts.exists():
        try:
            client.load_host_keys(str(known_hosts))
        except Exception as exc:  # noqa: BLE001
            raise PiError(f"Could not read {known_hosts}: {exc}") from exc
    client.set_missing_host_key_policy(_TofuPolicy(known_hosts, quiet=quiet))

    kwargs: dict[str, Any] = {
        "hostname": cfg["host"],
        "port": cfg["port"],
        "username": cfg["user"],
        "timeout": timeout,
        "allow_agent": False,
        "look_for_keys": bool(cfg.get("key_filename")),
    }
    if cfg.get("key_filename"):
        kwargs["key_filename"] = os.path.expanduser(cfg["key_filename"])
    elif cfg.get("password"):
        kwargs["password"] = cfg["password"]
    else:
        raise PiError(
            f"No credentials for {cfg['user']}@{cfg['host']}: set PI_PASSWORD or PI_SSH_KEY."
        )

    try:
        client.connect(**kwargs)
    except paramiko.AuthenticationException as exc:
        raise PiError(
            f"Authentication failed for {cfg['user']}@{cfg['host']}:{cfg['port']}"
        ) from exc
    except paramiko.SSHException as exc:
        if "host key" in str(exc).lower() or "server key" in str(exc).lower():
            raise PiError(
                f"Host key for {cfg['host']} changed. Verify the key and remove the "
                f"stale entry from {known_hosts} before continuing."
            ) from exc
        raise PiError(f"SSH error connecting to {cfg['host']}: {exc}") from exc
    except OSError as exc:
        raise PiError(f"Cannot reach {cfg['host']}:{cfg['port']}: {exc}") from exc

    if not quiet:
        print(f"Connected to {cfg['user']}@{cfg['host']}:{cfg['port']} ({cfg['role']})")
    return client


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #

DRY_RUN = False


def set_dry_run(enabled: bool) -> None:
    global DRY_RUN
    DRY_RUN = bool(enabled)


def run(
    client: paramiko.SSHClient,
    command: str,
    *,
    label: str = "",
    check: bool = True,
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
    sudo_password: str | None = None,
    mute: bool = False,
    mutating: bool = True,
) -> tuple[int, str, str]:
    """Run a remote command, return (exit_status, stdout, stderr).

    ``mutating=False`` marks read-only probes, which still execute under --dry-run.
    """
    display = label or command
    if DRY_RUN and mutating:
        if not mute:
            print(f"\n[dry-run] {display}")
        return (0, "", "")

    if not mute:
        print(f"\n--- {display}")

    stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
    if sudo_password:
        # Fed through the channel, never the command line or ps output.
        stdin.write(f"{sudo_password}\n")
        stdin.flush()

    # Read both streams at the same time: a chatty build that fills the stderr
    # window while we block on stdout.read() deadlocks until the socket timeout.
    chunks = [b"", b""]

    def _read(stream, slot: int) -> None:
        try:
            chunks[slot] = stream.read()
        except Exception as exc:  # channel closed/timeout; keep what we have
            chunks[slot] = f"[read error: {exc}]".encode()

    readers = [
        threading.Thread(target=_read, args=(stdout, 0), daemon=True),
        threading.Thread(target=_read, args=(stderr, 1), daemon=True),
    ]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join()

    out = chunks[0].decode("utf-8", errors="replace").strip()
    err = chunks[1].decode("utf-8", errors="replace").strip()
    try:
        status = stdout.channel.recv_exit_status()
    except Exception as exc:
        raise PiError(f"Lost the SSH channel for {display}: {exc}") from exc

    if out and not mute:
        print(out)
    if err and not mute:
        print(f"[stderr] {err}")

    if check and status != 0:
        raise PiError(
            f"Remote command failed (exit {status}): {display}\n{err or out or '(no output)'}"
        )
    return status, out, err


def run_lines(
    client: paramiko.SSHClient, command: str, **kwargs: Any
) -> list[str]:
    """Convenience wrapper returning stdout split into lines."""
    _, out, _ = run(client, command, **kwargs)
    return out.splitlines() if out else []


def upload_text(
    client: paramiko.SSHClient,
    content: str,
    remote_path: str,
    *,
    mode: int = 0o644,
    label: str = "",
    mkdir: bool = True,
) -> None:
    """Write a file over SFTP. Replaces the `cat << EOF` heredoc idiom."""
    target = label or remote_path
    if DRY_RUN:
        print(f"\n[dry-run] write {target}")
        return
    text = content.replace("\r\n", "\n")
    if mkdir:
        parent = os.path.dirname(remote_path)
        if parent:
            run(client, f"mkdir -p {shlex.quote(parent)}", mute=True)
    sftp = client.open_sftp()
    try:
        with sftp.open(remote_path, "wb") as handle:
            handle.write(text.encode("utf-8"))
        sftp.chmod(remote_path, mode)
    finally:
        sftp.close()
    print(f"\n--- wrote {target} ({len(text)} bytes, mode {oct(mode)})")


def upload_file(
    client: paramiko.SSHClient,
    local_path: Path,
    remote_path: str,
    *,
    mode: int = 0o644,
    normalize_newlines: bool = True,
    label: str = "",
) -> None:
    if not local_path.exists():
        raise PiError(f"Missing local file {local_path}")
    raw = local_path.read_bytes()
    if normalize_newlines:
        raw = raw.replace(b"\r\n", b"\n")
    target = label or remote_path
    if DRY_RUN:
        print(f"\n[dry-run] upload {local_path.name} -> {target}")
        return
    if normalize_newlines:
        content = raw.decode("utf-8", errors="replace")
        upload_text(client, content, remote_path, mode=mode, label=target)
        return
    parent = os.path.dirname(remote_path)
    if parent:
        run(client, f"mkdir -p {shlex.quote(parent)}", mute=True)
    sftp = client.open_sftp()
    try:
        with sftp.open(remote_path, "wb") as handle:
            handle.write(raw)
        sftp.chmod(remote_path, mode)
    finally:
        sftp.close()
    print(f"\n--- uploaded {local_path.name} -> {target}")


def upload_tree(
    client: paramiko.SSHClient,
    local_root: Path,
    remote_root: str,
    *,
    skip_dirs: tuple[str, ...] = ("__pycache__", ".pytest_cache", ".venv"),
    text_exts: tuple[str, ...] = (".py", ".sh", ".service", ".conf", ".toml", ".md", ".txt"),
) -> int:
    """Recursively upload a directory with LF normalization. Returns file count."""
    if DRY_RUN:
        print(f"\n[dry-run] upload tree {local_root} -> {remote_root}")
        return 0
    sftp = client.open_sftp()
    count = 0
    try:
        for dirpath, dirnames, filenames in os.walk(local_root):
            dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
            rel = Path(dirpath).relative_to(local_root)
            remote_dir = (
                remote_root if rel == Path(".") else f"{remote_root}/{rel.as_posix()}"
            )
            try:
                sftp.mkdir(remote_dir)
            except OSError:
                if not _is_dir(sftp, remote_dir):
                    raise
            for fname in sorted(filenames):
                lpath = Path(dirpath) / fname
                raw = lpath.read_bytes()
                if lpath.suffix in text_exts:
                    raw = raw.replace(b"\r\n", b"\n")
                with sftp.open(f"{remote_dir}/{fname}", "wb") as handle:
                    handle.write(raw)
                count += 1
    finally:
        sftp.close()
    print(f"\n--- uploaded {count} file(s) to {remote_root}")
    return count


def _is_dir(sftp: paramiko.SFTPClient, path: str) -> bool:
    try:
        return stat.S_ISDIR(sftp.stat(path).st_mode)
    except OSError:
        return False


def sudo(command: str) -> str:
    """Wrap a command in `sudo -S` (password is fed via stdin by run())."""
    return f"sudo -S {command}"


def confirm(prompt: str, *, assume_yes: bool = False) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        print(f"[skip] {prompt} (non-interactive; pass --yes to run)")
        return False
    answer = input(f"{prompt} [y/N] ").strip().lower()
    return answer in ("y", "yes")


def add_fleet_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--host", help="Override the host from the secrets file")
    parser.add_argument("--user", help="Override the SSH username")
    parser.add_argument("--port", type=int, help="Override the SSH port")
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Do not prompt before destructive steps",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print remote mutations without executing them",
    )


def apply_fleet_args(cfg: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "host", None):
        cfg["host"] = args.host
    if getattr(args, "user", None):
        cfg["user"] = args.user
    if getattr(args, "port", None):
        cfg["port"] = args.port
    set_dry_run(getattr(args, "dry_run", False))
    return cfg


def script_main_wrapper(fn: Any) -> int:
    """Standard entry: run fn(), turning PiError into a clean message + exit 1."""
    try:
        fn()
    except PiError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        return 130
    return 0
