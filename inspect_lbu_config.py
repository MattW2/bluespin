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
        
        # 1. View LBU configurations
        run_ssh_command(client, "cat /etc/lbu/exclude 2>&1")
        run_ssh_command(client, "cat /etc/apk/protected_list 2>&1")
        run_ssh_command(client, "lbu include")
        
        # 2. View files in /etc/lbu/
        run_ssh_command(client, "ls -la /etc/lbu/")
        
        # 3. List all files currently tracked by lbu (might be long, so grep sendspin)
        run_ssh_command(client, "lbu list | grep sendspin")
        
        # 4. Check if /etc/init.d/sendspin was excluded specifically
        run_ssh_command(client, "lbu list | grep init.d")
        
    finally:
        client.close()

if __name__ == "__main__":
    main()
