"""Deploy BlueSpin ROC Source to rasp-03.local using bt_source/deploy/secrets.env."""

from __future__ import annotations

import os
from pathlib import Path
import sys

try:
    import paramiko
except ImportError:
    print("Error: paramiko not installed. Please run inside the virtual environment.")
    sys.exit(1)

ROOT_DIR = Path(__file__).resolve().parent
BT_SOURCE_DIR = ROOT_DIR / "bt_source"
SECRETS_PATH = BT_SOURCE_DIR / "deploy" / "secrets.env"


def load_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        raise FileNotFoundError(
            f"Missing {path}. Copy bt_source/deploy/secrets.env.example to secrets.env first."
        )
    data: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip()
    return data


def run_ssh_command(client: paramiko.SSHClient, command: str) -> tuple[int, list[str]]:
    print(f"\n--- Running: {command} ---")
    _, stdout, stderr = client.exec_command(command)
    lines: list[str] = []
    while True:
        line = stdout.readline()
        if not line:
            break
        stripped = line.rstrip("\r\n")
        print(stripped)
        lines.append(stripped)
    err = stderr.read().decode("utf-8", errors="replace").strip()
    if err:
        print(f"STDERR: {err}")
    rc = stdout.channel.recv_exit_status()
    return rc, lines


def upload_tree_lf(sftp: paramiko.SFTPClient, local_root: Path, remote_root: str) -> None:
    """Upload a directory recursively, normalizing text files to LF."""
    text_exts = {".py", ".sh", ".service", ".conf", ".toml", ".md", ".env", ".txt"}
    for root, dirs, files in os.walk(local_root):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".pytest_cache")]
        rel = Path(root).relative_to(local_root)
        remote_dir = f"{remote_root}/{rel.as_posix()}" if rel != Path(".") else remote_root
        try:
            sftp.mkdir(remote_dir)
        except OSError:
            pass
        for fname in files:
            lpath = Path(root) / fname
            rpath = f"{remote_dir}/{fname}"
            raw = lpath.read_bytes()
            if lpath.suffix in text_exts:
                raw = raw.replace(b"\r\n", b"\n")
            with sftp.open(rpath, "wb") as dst:
                dst.write(raw)


def main() -> None:
    env_map = load_env_file(SECRETS_PATH)
    pi_host = env_map["PI_HOST"]
    pi_port = int(env_map.get("PI_PORT") or "22")
    pi_user = env_map.get("PI_USER") or "admin"
    pi_password = env_map.get("PI_PASSWORD") or None
    pi_key = env_map.get("PI_SSH_KEY") or None

    bluespin_env = "\n".join(
        f"{k}={v}" for k, v in env_map.items() if k.startswith("BLUESPIN_")
    ) + "\n"

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    connect_kwargs: dict[str, object] = {
        "hostname": pi_host,
        "port": pi_port,
        "username": pi_user,
        "timeout": 10,
    }
    if pi_key:
        connect_kwargs["key_filename"] = pi_key
    elif pi_password:
        connect_kwargs["password"] = pi_password

    print(f"Connecting to Source Pi {pi_user}@{pi_host}:{pi_port} ...")
    client.connect(**connect_kwargs)  # type: ignore[arg-type]
    try:
        remote_base = f"/home/{pi_user}/bluespin-pi"
        run_ssh_command(client, f"rm -rf {remote_base} && mkdir -p {remote_base}")

        sftp = client.open_sftp()
        try:
            for sub in ("bluespin_pi", "scripts", "systemd"):
                sub_remote = f"{remote_base}/{sub}"
                try:
                    sftp.mkdir(sub_remote)
                except OSError:
                    pass
                upload_tree_lf(sftp, BT_SOURCE_DIR / sub, sub_remote)

            for fname in ("pyproject.toml",):
                raw = (BT_SOURCE_DIR / fname).read_bytes().replace(b"\r\n", b"\n")
                with sftp.open(f"{remote_base}/{fname}", "wb") as dst:
                    dst.write(raw)

            with sftp.open(f"{remote_base}/bluespin.env", "wb") as dst:
                dst.write(bluespin_env.encode("utf-8"))
        finally:
            sftp.close()

        sudo_cmd = (
            f"echo '{pi_password}' | sudo -S" if pi_password else "sudo"
        )
        rc, _ = run_ssh_command(
            client,
            f"chmod +x {remote_base}/scripts/install.sh && "
            f"{sudo_cmd} mkdir -p /etc/bluespin && "
            f"{sudo_cmd} mv {remote_base}/bluespin.env /etc/bluespin/bluespin.env && "
            f"{sudo_cmd} chmod 0600 /etc/bluespin/bluespin.env && "
            f"{sudo_cmd} bash {remote_base}/scripts/install.sh",
        )
        if rc != 0:
            raise RuntimeError(f"install.sh exited with code {rc}")

        run_ssh_command(client, "systemctl status bluespin --no-pager | head -n 20")
        print("\nBlueSpin ROC Source deployed successfully!")
    finally:
        client.close()


if __name__ == "__main__":
    main()
