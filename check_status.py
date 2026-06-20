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
        
        # 1. Check services status
        print("\n--- OpenRC Service Status ---")
        run_ssh_command(client, "rc-service sendspin.boss status")
        run_ssh_command(client, "rc-service sendspin.usb status")
        run_ssh_command(client, "rc-service monitor-usb-dac status")
        
        # 2. Check running processes
        print("\n--- Process List ---")
        run_ssh_command(client, "ps w | grep -E 'sendspin|monitor-usb-dac'")
        
        # 3. Read logs of Allo Boss instance
        print("\n--- Allo Boss Logs (/var/log/sendspin.boss.log) ---")
        run_ssh_command(client, "cat /var/log/sendspin.boss.log")
        
        # 4. Read logs of USB DAC instance
        print("\n--- USB DAC Logs (/var/log/sendspin.usb.log) ---")
        run_ssh_command(client, "cat /var/log/sendspin.usb.log")

        # 5. Read logs of USB DAC Monitor
        print("\n--- USB DAC Monitor Logs (/var/log/monitor-usb-dac.log) ---")
        run_ssh_command(client, "cat /var/log/monitor-usb-dac.log")
        
    finally:
        client.close()
        print("SSH connection closed.")

if __name__ == "__main__":
    main()
