import json
import time
import sys
import os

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
    
    # Read output in real-time
    output_lines = []
    while True:
        line = stdout.readline()
        if not line:
            break
        stripped = line.strip()
        safe_line = stripped.encode('ascii', errors='replace').decode('ascii')
        print(f"STDOUT: {safe_line}")
        output_lines.append(stripped)
        
    error_output = stderr.read().decode('utf-8')
    if error_output:
        safe_err = error_output.strip().encode('ascii', errors='replace').decode('ascii')
        print(f"STDERR: {safe_err}")
        
    exit_status = stdout.channel.recv_exit_status()
    return exit_status, output_lines

def main():
    print(f"Connecting to Raspberry Pi at {PI_IP} as {PI_USERNAME}...")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    
    try:
        client.connect(PI_IP, username=PI_USERNAME, password=PI_PASSWORD, timeout=10)
        print("Connected successfully!")
    except Exception as e:
        print(f"Failed to connect: {e}")
        sys.exit(1)
        
    try:
        # Step 1: Enable community repositories
        print("\n--- Enabling Community Repositories ---")
        run_ssh_command(client, "cat /etc/apk/repositories")
        # Uncomment community repo
        run_ssh_command(client, "sed -i 's/^#\\(.*\\/community\\)/\\1/' /etc/apk/repositories")
        print("Updated repositories:")
        run_ssh_command(client, "cat /etc/apk/repositories")
        run_ssh_command(client, "apk update")
        
        # Step 2: Install system packages
        print("\n--- Installing System Packages ---")
        run_ssh_command(client, "apk add python3 py3-pip py3-aiohttp py3-websockets py3-zeroconf py3-numpy py3-pillow py3-cffi py3-cryptography alsa-utils alsa-lib usbutils")
        
        # Step 3: Install sendspin
        print("\n--- Installing Sendspin ---")
        run_ssh_command(client, "pip install --break-system-packages sendspin")
        
        # Step 4: USB DAC Diagnostics
        print("\n--- USB DAC Diagnostics ---")
        print("USB devices (lsusb):")
        run_ssh_command(client, "lsusb")
        
        print("Loading usb audio module...")
        run_ssh_command(client, "modprobe snd-usb-audio")
        
        print("Active sound cards:")
        run_ssh_command(client, "cat /proc/asound/cards")
        run_ssh_command(client, "aplay -l")
        
        print("Recent dmesg entries for USB/Audio:")
        run_ssh_command(client, "dmesg | grep -i -E 'usb|audio|snd' | tail -n 30")
        
    finally:
        client.close()
        print("\nSSH connection closed.")

if __name__ == "__main__":
    main()
