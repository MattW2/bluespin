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

def run_ssh_command(client, command):
    print(f"\n--- Running: {command} ---")
    stdin, stdout, stderr = client.exec_command(command)
    
    # Read output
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
        print("Connected successfully!")
        
        # 1. Locate sendspin binary
        print("\nLocating sendspin binary path...")
        _, lines = run_ssh_command(client, "which sendspin")
        sendspin_path = lines[0] if lines else "/usr/bin/sendspin"
        print(f"Sendspin path: {sendspin_path}")
        
        service_script = f"""#!/sbin/openrc-run

name="Sendspin Daemon"
description="Sendspin multi-room audio client instance ($RC_SVCNAME)"

supervisor="supervise-daemon"

# Load configuration if it exists
[ -f "/etc/conf.d/$RC_SVCNAME" ] && . "/etc/conf.d/$RC_SVCNAME"

# Command configuration
command="{sendspin_path}"
command_args="daemon --name \\"${{SENDSPIN_NAME:-$RC_SVCNAME}}\\" ${{SENDSPIN_ARGS}}"

# Log files for supervision
supervise_daemon_args="--stdout /var/log/$RC_SVCNAME.log --stderr /var/log/$RC_SVCNAME.log"

depend() {{
    need net
    after alsasound
}}
"""
        # Upload service script
        print("\nWriting OpenRC service script to /etc/init.d/sendspin...")
        # Escape single quotes and write
        run_ssh_command(client, f"cat << 'EOF' > /etc/init.d/sendspin\n{service_script}\nEOF")
        run_ssh_command(client, "chmod +x /etc/init.d/sendspin")
        
        # 3. Write configurations for both instances in /etc/conf.d/
        print("\nWriting configurations in /etc/conf.d/...")
        
        # Instance 1: Allo Boss DAC (device index 0)
        boss_conf = """SENDSPIN_NAME="Kitchen Media Pi"
SENDSPIN_ARGS="--audio-device 0 --port 8927 --id sendspin-boss"
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/conf.d/sendspin.boss\n{boss_conf}\nEOF")
        
        # Instance 2: USB DAC (device index 1)
        usb_conf = """SENDSPIN_NAME="Deck Media Pi"
SENDSPIN_ARGS="--audio-device 1 --port 8928 --id sendspin-usb"
"""
        run_ssh_command(client, f"cat << 'EOF' > /etc/conf.d/sendspin.usb\n{usb_conf}\nEOF")
        
        # 4. Create symlinks for OpenRC multiplexing
        print("\nCreating OpenRC service symlinks...")
        run_ssh_command(client, "ln -sf /etc/init.d/sendspin /etc/init.d/sendspin.boss")
        run_ssh_command(client, "ln -sf /etc/init.d/sendspin /etc/init.d/sendspin.usb")
        
        # 5. Add services to default runlevel so they start at boot
        print("\nAdding services to start at boot (rc-update)...")
        run_ssh_command(client, "rc-update add sendspin.boss default")
        run_ssh_command(client, "rc-update add sendspin.usb default")
        
        # 6. Start the services
        print("\nStarting Sendspin services...")
        run_ssh_command(client, "rc-service sendspin.boss restart")
        run_ssh_command(client, "rc-service sendspin.usb restart")
        
        # 7. Add pip libraries, binary, and init scripts to Alpine LBU backup protection
        print("\nAdding Python packages, binary, and init.d scripts to LBU protect list...")
        run_ssh_command(client, f"lbu add {sendspin_path}")
        # /etc/init.d/ is excluded by default in Alpine, so we must add our scripts explicitly
        run_ssh_command(client, "lbu add /etc/init.d/sendspin")
        run_ssh_command(client, "lbu add /etc/init.d/sendspin.boss")
        run_ssh_command(client, "lbu add /etc/init.d/sendspin.usb")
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
        run_ssh_command(client, "lbu commit -d")
        
        # 9. Verify running processes
        print("\nVerifying running sendspin services...")
        run_ssh_command(client, "rc-service sendspin.boss status")
        run_ssh_command(client, "rc-service sendspin.usb status")
        run_ssh_command(client, "ps w | grep sendspin")
        
        print("\nDeployment completed successfully!")
        
    finally:
        client.close()
        print("SSH connection closed.")

if __name__ == "__main__":
    main()
