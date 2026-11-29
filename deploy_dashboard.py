import json
import os
import sys

try:
    import paramiko
except ImportError:
    print("Error: paramiko not installed. Please run inside the virtual environment.")
    sys.exit(1)

secrets_path = os.path.join(os.path.dirname(__file__), "secrets.json")
with open(secrets_path, "r") as f:
    secrets = json.load(f)

PI_IP = secrets["PI_IP"]
PI_USERNAME = secrets["PI_USERNAME"]
PI_PASSWORD = secrets["PI_PASSWORD"]
DASHBOARD_PORT = str(secrets.get("DASHBOARD_PORT", 80))


def run_ssh_command(client, command):
    print(f"\n--- Running: {command} ---")
    stdin, stdout, stderr = client.exec_command(command)
    output_lines = []
    while True:
        line = stdout.readline()
        if not line:
            break
        stripped = line.strip()
        print(stripped)
        output_lines.append(stripped)
    err = stderr.read().decode("utf-8")
    if err:
        print(f"STDERR/Error: {err.strip()}")
    exit_status = stdout.channel.recv_exit_status()
    return exit_status, output_lines


def main():
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    local_dashboard = os.path.join(os.path.dirname(__file__), "dashboard_server.py")
    if not os.path.exists(local_dashboard):
        print(f"Error: {local_dashboard} not found.")
        sys.exit(1)

    try:
        client.connect(PI_IP, username=PI_USERNAME, password=PI_PASSWORD, timeout=10)
        print(f"Connected successfully to {PI_IP}!")

        # 1. Upload dashboard_server.py -> /usr/bin/pi-dashboard
        print("\n1. Uploading dashboard_server.py to /usr/bin/pi-dashboard...")
        sftp = client.open_sftp()
        with open(local_dashboard, "rb") as src:
            content = src.read().replace(b"\r\n", b"\n")
        with sftp.open("/usr/bin/pi-dashboard", "wb") as dst:
            dst.write(content)
        sftp.close()
        run_ssh_command(client, "chmod +x /usr/bin/pi-dashboard")

        # 2. Write /etc/conf.d/pi-dashboard
        print("\n2. Writing /etc/conf.d/pi-dashboard...")
        conf_content = f'DASHBOARD_HOST="0.0.0.0"\nDASHBOARD_PORT="{DASHBOARD_PORT}"\n'
        run_ssh_command(client, f"cat << 'EOF' > /etc/conf.d/pi-dashboard\n{conf_content}EOF")

        # 3. Write OpenRC service script /etc/init.d/pi-dashboard
        print("\n3. Writing OpenRC service script /etc/init.d/pi-dashboard...")
        init_script = """#!/sbin/openrc-run

name="Pi Sendspin Dashboard"
description="Lightweight web status dashboard for Raspberry Pi and Sendspin"
supervisor="supervise-daemon"

[ -f "/etc/conf.d/$RC_SVCNAME" ] && . "/etc/conf.d/$RC_SVCNAME"

command="/usr/bin/python3"
command_args="/usr/bin/pi-dashboard"
supervise_daemon_args="--stdout /var/log/pi-dashboard.log --stderr /var/log/pi-dashboard.log"

depend() {
    need net
    after sendspin.boss sendspin.usb
}

start_pre() {
    [ -n "$DASHBOARD_HOST" ] && export DASHBOARD_HOST
    [ -n "$DASHBOARD_PORT" ] && export DASHBOARD_PORT
    return 0
}
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/init.d/pi-dashboard\n{init_script}EOF")
        run_ssh_command(client, "chmod +x /etc/init.d/pi-dashboard")

        # 4. Enable at boot
        print("\n4. Adding pi-dashboard to default runlevel...")
        run_ssh_command(client, "rc-update add pi-dashboard default")

        # 5. Restart service (and clear old polling lines from log)
        print("\n5. Starting pi-dashboard service...")
        run_ssh_command(client, ": > /var/log/pi-dashboard.log")
        run_ssh_command(client, "rc-service pi-dashboard restart")

        # 6. Register with LBU and commit
        print("\n6. Registering files with LBU and committing overlay...")
        run_ssh_command(client, "lbu add /usr/bin/pi-dashboard")
        run_ssh_command(client, "lbu add /etc/init.d/pi-dashboard")
        run_ssh_command(client, "lbu add /etc/conf.d/pi-dashboard")
        run_ssh_command(client, "[ -d /var/lib/beszel-agent ] && lbu add /var/lib/beszel-agent || true")
        run_ssh_command(client, "TMPDIR=/dev/shm lbu commit -d")

        # 7. Verify service and API
        print("\n7. Verifying pi-dashboard status and HTTP response...")
        run_ssh_command(client, "rc-service pi-dashboard status")
        run_ssh_command(client, f"python3 -c 'import urllib.request, json; d=json.loads(urllib.request.urlopen(\"http://127.0.0.1:{DASHBOARD_PORT}/api/status\", timeout=5).read()); print(\"OK:\", d[\"system\"][\"hostname\"], \"zones:\", len(d[\"zones\"]), \"codes:\", [(z[\"id\"], z[\"latest_pairing_code\"]) for z in d[\"zones\"]])'")

        print(f"\nDashboard deployed! Open: http://{PI_IP}" + ("" if DASHBOARD_PORT == "80" else f":{DASHBOARD_PORT}"))
    finally:
        client.close()
        print("SSH connection closed.")


if __name__ == "__main__":
    main()
