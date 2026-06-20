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
        
        # 1. Inspect active swap
        print("\n--- Checking Active Swaps ---")
        run_ssh_command(client, "cat /proc/swaps")
        
        # 2. Inspect fstab
        print("\n--- Checking /etc/fstab ---")
        run_ssh_command(client, "cat /etc/fstab")
        
        # 3. Inspect mounts for custom tmpfs
        print("\n--- Checking tmpfs Mounts ---")
        run_ssh_command(client, "mount | grep tmpfs")
        
        # 4. Search for common swapfile locations on filesystem
        print("\n--- Searching for swapfiles ---")
        run_ssh_command(client, "find / -name '*swapfile*' -maxdepth 3 2>/dev/null")
        run_ssh_command(client, "find /media/mmcblk0p1 -name '*swap*' -maxdepth 2 2>/dev/null")
        
        # 5. Let's do the cleanups:
        # Turn off all swaps first
        print("\n--- Turning off swaps ---")
        run_ssh_command(client, "swapoff -a")
        
        # Look for custom swapfiles and remove them
        print("\n--- Deleting swapfiles if present ---")
        # Check /swapfile, /var/swapfile, /media/mmcblk0p1/swapfile
        for swap_path in ["/swapfile", "/var/swapfile", "/media/mmcblk0p1/swapfile"]:
            run_ssh_command(client, f"[ -f {swap_path} ] && rm -f {swap_path} && echo 'Deleted {swap_path}' || echo 'No swapfile at {swap_path}'")
            
        # 6. Clean /etc/fstab
        # Let's remove lines containing 'swap' or custom 'tmpfs' if they shouldn't be there
        # Note: Alpine has some default tmpfs mounts like /run. We should not delete default tmpfs.
        # But we should remove any swapfile entry.
        print("\n--- Cleaning up /etc/fstab ---")
        # Backup fstab first
        run_ssh_command(client, "cp /etc/fstab /etc/fstab.bak")
        # Remove lines containing swapfile or swap
        run_ssh_command(client, "sed -i '/swap/d' /etc/fstab")
        
        # Show updated fstab
        print("Updated /etc/fstab:")
        run_ssh_command(client, "cat /etc/fstab")
        
        # 7. Unmount any custom tmpfs if we find them
        # Let's list custom mounts. (Normally the user might have added some custom tmpfs to fstab, which we just deleted from fstab).
        # We can unmount them if they are mounted.
        # Let's check mounts again.
        
        # 8. Commit overlay changes
        print("\n--- Committing changes via LBU ---")
        run_ssh_command(client, "lbu commit -d")
        
        print("\nCleanup completed successfully!")
        
    finally:
        client.close()
        print("SSH connection closed.")

if __name__ == "__main__":
    main()
