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
        
        # 1. Inspect existing loop devices
        print("\n--- Inspecting Loop Devices ---")
        run_ssh_command(client, "losetup -a")
        
        # 2. Disable loop swap if active
        print("\n--- Disabling Loop Swap ---")
        run_ssh_command(client, "swapoff /dev/loop1")
        
        # 3. Detach loop device
        print("\n--- Detaching loop1 ---")
        run_ssh_command(client, "losetup -d /dev/loop1")
        
        # Double check all loop devices after detaching
        run_ssh_command(client, "losetup -a")
        
        # 4. Clean up directories from SD card
        print("\n--- Deleting Temp Build Folders from SD Card ---")
        run_ssh_command(client, "rm -rf /media/mmcblk0p1/tmp /media/mmcblk0p1/pip_cache")
        
        # Verify deletion
        run_ssh_command(client, "ls -la /media/mmcblk0p1")
        
        # 5. Remove build-base and python3-dev if installed
        print("\n--- Removing compiler/build packages ---")
        run_ssh_command(client, "apk del build-base python3-dev")
        
        # 6. Commit overlay changes
        print("\n--- Committing clean state via LBU ---")
        run_ssh_command(client, "lbu commit -d")
        
        print("\nLoop device and build-tool cleanup completed successfully!")
        
    finally:
        client.close()
        print("SSH connection closed.")

if __name__ == "__main__":
    main()
