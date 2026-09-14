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

start_pre() {{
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
        
        # 4a. Write USB DAC monitoring script
        print("\nWriting USB DAC monitoring script to /usr/bin/monitor-usb-dac...")
        monitor_script = """#!/bin/sh
WAS_CONNECTED=0

if [ ! -d "/proc/asound/card1" ]; then
    rc-service sendspin.usb stop >/dev/null 2>&1
fi

while true; do
    if [ -d "/proc/asound/card1" ]; then
        IS_CONNECTED=1
    else
        IS_CONNECTED=0
    fi

    if [ $IS_CONNECTED -ne $WAS_CONNECTED ]; then
        if [ $IS_CONNECTED -eq 1 ]; then
            echo "$(date): USB DAC connected. Starting sendspin.usb..."
            rc-service sendspin.usb start
        else
            echo "$(date): USB DAC disconnected. Stopping sendspin.usb..."
            rc-service sendspin.usb stop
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

        # 5b. Patch MediaCommand enum in aiosendspin to include SEEK and SEEK_RELATIVE
        print("\nPatching MediaCommand in aiosendspin/models/types.py...")
        try:
            types_path = "/usr/lib/python3.14/site-packages/aiosendspin/models/types.py"
            with sftp.open(types_path, "r") as f:
                types_content = f.read().decode()
            if 'SEEK = "seek"' not in types_content:
                target = '    SWITCH = "switch"\n'
                replacement = '    SWITCH = "switch"\n    SEEK = "seek"\n    SEEK_RELATIVE = "seek_relative"\n'
                if target in types_content:
                    new_types_content = types_content.replace(target, replacement, 1)
                    with sftp.open(types_path, "w") as f:
                        f.write(new_types_content.encode())
                    print("Successfully patched MediaCommand with SEEK and SEEK_RELATIVE.")
                else:
                    print("Warning: target string SWITCH = 'switch' not found in types.py")
            else:
                print("MediaCommand already contains SEEK and SEEK_RELATIVE.")
        except Exception as e:
            print(f"Error patching types.py: {e}")
        finally:
            sftp.close()
        
        # 6. Start the services
        print("\nStarting Sendspin services...")
        run_ssh_command(client, "rc-service sendspin.boss restart")
        run_ssh_command(client, "rc-service sendspin.usb restart")
        run_ssh_command(client, "rc-service monitor-usb-dac restart")
        
        # 7. Add pip libraries, binary, and init scripts to Alpine LBU backup protection
        print("\nAdding Python packages, binary, and init.d scripts to LBU protect list...")
        run_ssh_command(client, f"lbu add {sendspin_path}")
        # /etc/init.d/ is excluded by default in Alpine, so we must add our scripts explicitly
        run_ssh_command(client, "lbu add /etc/init.d/sendspin")
        run_ssh_command(client, "lbu add /etc/init.d/sendspin.boss")
        run_ssh_command(client, "lbu add /etc/init.d/sendspin.usb")
        run_ssh_command(client, "lbu add /usr/bin/monitor-usb-dac")
        run_ssh_command(client, "lbu add /etc/init.d/monitor-usb-dac")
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
        run_ssh_command(client, "rc-service monitor-usb-dac status")
        run_ssh_command(client, "ps w | grep sendspin")
        run_ssh_command(client, "ps w | grep monitor-usb-dac")
        
        print("\nDeployment completed successfully!")
        
    finally:
        client.close()
        print("SSH connection closed.")

if __name__ == "__main__":
    main()
