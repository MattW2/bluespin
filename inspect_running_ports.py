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
        
        # Check listening ports
        run_ssh_command(client, "netstat -lntp || netstat -lnt")
        
        # Check active services
        run_ssh_command(client, "ps w | grep sendspin")
        
        # Show Boss logs
        print("\n--- sendspin.boss.log ---")
        run_ssh_command(client, "cat /var/log/sendspin.boss.log")
        
        # Show USB logs
        print("\n--- sendspin.usb.log ---")
        run_ssh_command(client, "cat /var/log/sendspin.usb.log")
        
    finally:
        client.close()

if __name__ == "__main__":
    main()
