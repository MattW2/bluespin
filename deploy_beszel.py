import json
import os
import sys

try:
    import paramiko
except ImportError:
    print("Error: paramiko not installed. Please run inside the virtual environment.")
    sys.exit(1)

# Load secrets
secrets_path = os.path.join(os.path.dirname(__file__), "secrets.json")
with open(secrets_path, "r") as f:
    secrets = json.load(f)

PI_IP = secrets["PI_IP"]
PI_USERNAME = secrets["PI_USERNAME"]
PI_PASSWORD = secrets["PI_PASSWORD"]

# Optional Beszel config from secrets.json or local env
BESZEL_HUB_URL = secrets.get("BESZEL_HUB_URL", "")
BESZEL_TOKEN = secrets.get("BESZEL_TOKEN", "")
BESZEL_KEY = secrets.get("BESZEL_KEY", "")
BESZEL_PORT = secrets.get("BESZEL_PORT", "45876")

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
    err = stderr.read().decode('utf-8')
    if err:
        print(f"STDERR/Error: {err.strip()}")
    exit_status = stdout.channel.recv_exit_status()
    return exit_status, output_lines

def main():
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    
    try:
        client.connect(PI_IP, username=PI_USERNAME, password=PI_PASSWORD, timeout=10)
        print("Connected successfully to Raspberry Pi!")

        # 1. Download and install beszel-agent binary
        print("\n1. Installing beszel-agent static binary...")
        install_cmd = (
            "wget -qO- https://github.com/henrygd/beszel/releases/latest/download/beszel-agent_linux_armv7.tar.gz "
            "| tar -xz -C /usr/bin/ beszel-agent && chmod +x /usr/bin/beszel-agent"
        )
        run_ssh_command(client, install_cmd)
        run_ssh_command(client, "/usr/bin/beszel-agent -v")

        # 2. Write OpenRC service script /etc/init.d/beszel-agent
        print("\n2. Writing OpenRC service script /etc/init.d/beszel-agent...")
        init_script = """#!/sbin/openrc-run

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
        sftp = client.open_sftp()
        with sftp.open("/etc/init.d/beszel-agent", "w") as f:
            f.write(init_script)
        sftp.close()
        run_ssh_command(client, "chmod +x /etc/init.d/beszel-agent")

        # 3. Write configuration file /etc/conf.d/beszel-agent
        print("\n3. Writing configuration file /etc/conf.d/beszel-agent...")
        conf_content = f"""# Beszel Agent Configuration (/etc/conf.d/beszel-agent)
#
# MODE 1: Push Mode (Agent connects outbound to Beszel Hub - recommended)
# ----------------------------------------------------------------------
HUB_URL="{BESZEL_HUB_URL}"
TOKEN="{BESZEL_TOKEN}"

# MODE 2: Pull Mode (Hub connects to Agent on PORT)
# -------------------------------------------------
PORT="{BESZEL_PORT}"
KEY="{BESZEL_KEY}"

# Optional Settings
# -----------------
# Extra filesystems to monitor (monitoring the SD card boot/storage partition):
EXTRA_FILESYSTEMS="/media/mmcblk0p1"
# LOG_LEVEL="info"
"""
        sftp = client.open_sftp()
        # Check if already exists and has user data
        existing_conf = ""
        try:
            with sftp.open("/etc/conf.d/beszel-agent", "r") as f:
                existing_conf = f.read().decode()
        except IOError:
            pass

        # If local secrets.json has values, write them. If not, preserve existing if present.
        if BESZEL_HUB_URL or BESZEL_KEY:
            with sftp.open("/etc/conf.d/beszel-agent", "w") as f:
                f.write(conf_content)
            print("Wrote configuration from secrets.json to /etc/conf.d/beszel-agent")
        elif existing_conf and ("HUB_URL=\"http" in existing_conf or "KEY=\"ssh-" in existing_conf):
            print("Existing /etc/conf.d/beszel-agent has custom config; preserving it.")
        else:
            with sftp.open("/etc/conf.d/beszel-agent", "w") as f:
                f.write(conf_content)
            print("Wrote configuration template to /etc/conf.d/beszel-agent")
        sftp.close()

        # 4. Enable service on boot in OpenRC
        print("\n4. Enabling beszel-agent in OpenRC default runlevel...")
        run_ssh_command(client, "rc-update add beszel-agent default")

        # 5. Add to LBU tracking
        print("\n5. Adding to LBU tracking list...")
        run_ssh_command(client, "lbu add /usr/bin/beszel-agent")
        run_ssh_command(client, "lbu add /etc/init.d/beszel-agent")
        run_ssh_command(client, "lbu add /var/lib/beszel-agent")

        # 6. Start / restart service
        print("\n6. Starting/Restarting beszel-agent service...")
        run_ssh_command(client, "rc-service beszel-agent restart")

        # 7. Commit overlay to SD card
        print("\n7. Committing changes to RAM overlay (lbu commit)...")
        run_ssh_command(client, "lbu commit -d")

        # 8. Check service status and logs
        print("\n8. Checking beszel-agent service status...")
        run_ssh_command(client, "rc-service beszel-agent status")
        run_ssh_command(client, "tail -n 10 /var/log/beszel-agent.log")

        print("\nBeszel Agent installed and started successfully!")

    finally:
        client.close()
        print("SSH connection closed.")

if __name__ == "__main__":
    main()
