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
    print(stdout.read().decode('utf-8', errors='ignore'))
    err = stderr.read().decode('utf-8', errors='ignore')
    if err:
        print(f"Error: {err.strip()}")

def main():
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    
    try:
        client.connect(PI_IP, username=PI_USERNAME, password=PI_PASSWORD, timeout=10)
        print("Connected successfully!")
        
        # 1. Check if sendspin executable exists
        run_ssh_command(client, "ls -lh /usr/bin/sendspin")
        
        # 2. Check if python packages exist
        run_ssh_command(client, "python3 -c 'import sendspin; print(\"sendspin is importable\")' 2>&1")
        
        # 3. Check what's in /etc/runlevels/default
        run_ssh_command(client, "ls -la /etc/runlevels/default")
        
        # 4. Check service status
        run_ssh_command(client, "rc-status default")
        run_ssh_command(client, "rc-service sendspin.boss status")
        run_ssh_command(client, "rc-service sendspin.usb status")
        
        # 5. Check process list
        run_ssh_command(client, "ps w | grep sendspin")
        
        # 6. Check syslog for sendspin errors during boot
        run_ssh_command(client, "grep -i -E 'sendspin|supervise' /var/log/messages | tail -n 30")
        
        # 7. Check instance logs
        print("\n--- sendspin.boss.log ---")
        run_ssh_command(client, "cat /var/log/sendspin.boss.log 2>&1")
        print("\n--- sendspin.usb.log ---")
        run_ssh_command(client, "cat /var/log/sendspin.usb.log 2>&1")
        
    finally:
        client.close()

if __name__ == "__main__":
    main()
