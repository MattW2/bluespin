# Walkthrough: Raspberry Pi Sendspin Setup & Maintenance Guide

This document provides complete instructions for setting up a new diskless Alpine Linux system from scratch to run multiplexed `sendspin` services, and maintaining/debugging an existing system.

> [!NOTE]
> The canonical copies of the receiver's OpenRC, PipeWire, WirePlumber, ALSA and helper scripts now live in [`receiver/system/`](receiver/system/). The inline scripts below are illustrative walkthroughs; `python -m fleet deploy receiver` uploads the files verbatim. When the two disagree, `receiver/system/` is authoritative.

---

## 🎵 Hardware Architecture

The system is configured on a **Raspberry Pi 3B** running Alpine Linux in diskless mode (entirely in RAM). It runs two independent `sendspin` daemon instances pointing to two distinct audio devices:

1. **Kitchen Media Pi (Allo Boss DAC)**
   * **Connection:** I2S DAC connected to the RPi's GPIO header.
   * **ALSA Mapping:** Card `0`, Device `hw:0,0` (`BossDAC`).
   * **OpenRC Service:** `sendspin.boss` (Port `8927`, Client ID `sendspin-boss`).
2. **Deck Media Pi (Apple USB-C DAC)**
   * **Connection:** USB-C to 3.5mm DAC plugged into a USB port.
   * **ALSA Mapping:** Card `1`, Device `hw:1,0` (`A`).
   * **OpenRC Service:** `sendspin.usb` (Port `8928`, Client ID `sendspin-usb`).
   * > [!IMPORTANT]
     > **Apple DAC Jack Detection:** The Apple USB-C DAC has automatic load/impedance detection. If a 3.5mm headphone/aux cable is **not physically plugged in**, the ALSA subsystem will not register card index 1, causing the service to fail to bind.

---

## 🚀 Setting Up a New System (From Scratch)

### 1. Alpine Diskless Installation & Hardware Configuration
1. **Format SD Card:** Format a high-quality microSD card to FAT32.
2. **Extract Alpine:** Download the **Alpine Linux for Raspberry Pi** tarball (`aarch64` or `armhf` depending on Pi version) and extract it directly onto the root of the SD card.
3. **Configure Hardware (`usercfg.txt`):**
   Alpine's `config.txt` is updated during upgrades and includes `usercfg.txt` for custom hardware configurations. Create a file named `usercfg.txt` in the root of the SD card and add the following lines:
   ```txt
   # Enable Allo Boss DAC overlay
   dtoverlay=allo-boss-dac-pcm512x-audio
   # Reduce GPU memory (headless audio receiver does not need a display)
   gpu_mem=16
   ```

### 2. Headless Operation Setup (Optional)
Since Alpine is built to be ultra-minimal, it does not support automatic configuration via a `/boot/ssh` file out of the box like Raspberry Pi OS. You can choose one of the following methods to boot headlessly:

#### Method A: Ethernet Connection (Easiest)
1. Plug the Pi directly into your network router using an Ethernet cable.
2. Power on the Pi. The default Alpine image will run DHCP on the ethernet port and assign an IP address.
3. Find the Pi's IP address from your router's DHCP lease page or using a network scanner.
4. If you have serial console pins connected, you can run the setup locally. Otherwise, log in via a monitor/keyboard first, or see Method B to pre-configure SSH and Wi-Fi on the SD card on your computer before first boot.

#### Method B: Pre-configured Bootstrap Overlay (True Headless)
To boot the Pi headlessly on Wi-Fi with SSH enabled from the start:
1. You must place a pre-built bootstrap overlay (`localhost.apkovl.tar.gz`) on the root of the SD card before booting.
2. You can use community utilities like [alpine-linux-headless-bootstrap](https://github.com/macmpi/alpine-linux-headless-bootstrap) to generate this overlay file. The tool allows you to specify:
   * **Wi-Fi Credentials (`wpa_supplicant.conf`)**
   * **SSH Keys / Root Password**
   * **Network Interface Configuration**
3. Once generated, place the `localhost.apkovl.tar.gz` on the root of the SD card alongside the Alpine boot files, insert it, and boot the Pi. It will automatically connect to Wi-Fi and enable SSH.

### 3. Run Setup & Initialize RAM Overlay
Once you have gained access (either via console or bootstrap SSH), perform the initial Alpine configuration:
1. Log in as `root` (default password is empty if not boot-strapped).
2. Run `setup-alpine` to configure keyboard layout, system hostname, timezones, and your root password.
3. When prompted to select where to save system configurations, choose **`none`** (ensuring the system runs entirely in diskless/RAM mode).
4. Save the configured RAM overlay to the SD card:
   ```bash
   lbu commit -d
   ```

### 4. Prepare the Host Environment
On your Windows development host, set up the project folder:
```powershell
# Create virtual environment
python -m venv .venv
.venv\Scripts\activate

# Install SSH automation client
pip install paramiko
```
Create `secrets.json` containing the Pi's SSH credentials:
```json
{
  "PI_IP": "192.168.1.17",
  "PI_USERNAME": "root",
  "PI_PASSWORD": "yourpassword"
}
```

### 5. Install System Dependencies & Sendspin
Configure the local APK cache on the SD card boot media so package files survive reboots and do not consume system memory:
```bash
# Enable local cache on SD card mount
setup-apkcache /media/mmcblk0p1/cache
```

Enable the **Alpine community repository** by uncommenting the community line in `/etc/apk/repositories`:
```bash
sed -i 's/^#\(.*\/community\)/\1/' /etc/apk/repositories
apk update
```

Install system-level Python, zeroconf, websockets, mathematical audio libraries, and sound utilities:
```bash
apk add python3 py3-pip py3-aiohttp py3-websockets py3-zeroconf py3-numpy py3-pillow py3-cffi alsa-utils alsa-lib usbutils
```

Install `sendspin` globally via pip:
```bash
pip install --break-system-packages sendspin
```

> [!NOTE]
> **Music Assistant compatibility (verify, do not patch blindly):** `sendspin` pins an `aiosendspin` that must understand `MediaCommand.SEEK` / `SEEK_RELATIVE`, otherwise Music Assistant's `ServerStatePayload` fails to deserialize. The currently installed aiosendspin already contains both values, and **nothing in this repo patches site-packages**. Check before deploying a new `sendspin`:
>
> ```sh
> python3 -c "import aiosendspin.models.types as t; print([m.name for m in t.MediaCommand])"
> ```
>
> If `SEEK`/`SEEK_RELATIVE` are missing, upgrade `aiosendspin` (or add the two enum members to `/usr/lib/python3.*/site-packages/aiosendspin/models/types.py` by hand and commit the overlay).

---

### 6. Create Multiplexed OpenRC Services
Standard OpenRC process matching fails when running multiple instances of python daemons. To avoid PID matching conflicts, we use OpenRC's native `supervise-daemon`.

#### A. Base Service Script
Create `/etc/init.d/sendspin`:
```bash
#!/sbin/openrc-run

name="Sendspin Daemon"
description="Sendspin multi-room audio client instance ($RC_SVCNAME)"
supervisor="supervise-daemon"

# Load config if it exists
[ -f "/etc/conf.d/$RC_SVCNAME" ] && . "/etc/conf.d/$RC_SVCNAME"

command="/usr/bin/sendspin"
command_args="daemon --name \"${SENDSPIN_NAME:-$RC_SVCNAME}\" ${SENDSPIN_ARGS}"
supervise_daemon_args="--stdout /var/log/$RC_SVCNAME.log --stderr /var/log/$RC_SVCNAME.log"

depend() {
    need net
    after alsasound
}

start_pre() {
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
}
```
Make the script executable:
```bash
chmod +x /etc/init.d/sendspin
```

#### B. Instance Configurations
Create the Allo Boss config `/etc/conf.d/sendspin.boss`:
```ini
SENDSPIN_NAME="Kitchen Media Pi"
SENDSPIN_ARGS="--audio-device 0 --port 8927 --id sendspin-boss"
```

Create the USB DAC config `/etc/conf.d/sendspin.usb`:
```ini
SENDSPIN_NAME="Deck Media Pi"
SENDSPIN_ARGS="--audio-device 1 --port 8928 --id sendspin-usb"
```

#### C. Create Symlinks for OpenRC Multiplexing
Link the instance names to the base script:
```bash
ln -sf /etc/init.d/sendspin /etc/init.d/sendspin.boss
ln -sf /etc/init.d/sendspin /etc/init.d/sendspin.usb
```

#### D. Enable Services on Boot
Add both instances to Alpine's `default` runlevel:
```bash
rc-update add sendspin.boss default
rc-update add sendspin.usb default
```

---

### 7. Configure Backup & Persist Overlay (LBU)
Because the init scripts are placed in `/etc/init.d/` (which is excluded by default from automated LBU backups), they **must be explicitly added to the LBU tracking list**.

```bash
# Add bin files & libraries
lbu add /usr/bin/sendspin
lbu add /usr/lib/python3.14/site-packages

# Add service configurations and scripts
lbu add /etc/init.d/sendspin
lbu add /etc/init.d/sendspin.boss
lbu add /etc/init.d/sendspin.usb
```

Commit overlay changes to write the backup file (`localhost.apkovl.tar.gz`) to the boot partition:
```bash
lbu commit -d
```

### 8. USB DAC Connection Monitor (Auto Start/Stop)
An Apple USB-C to 3.5mm DAC only registers its ALSA card (typically `card1`) when a physical 3.5mm audio cable is plugged into the headphone jack. To prevent the service from crashing or defaulting back to the Allo Boss DAC, a lightweight monitor daemon is deployed to `/usr/bin/monitor-usb-dac`.

This monitor automatically detects physical cable plug/unplug events and starts or stops the `sendspin.usb` service dynamically.

To configure and enable it:
```bash
# Uploaded script at /usr/bin/monitor-usb-dac
# Uploaded OpenRC service script at /etc/init.d/monitor-usb-dac

# Add service to start at boot
rc-update add monitor-usb-dac default

# Start the monitoring daemon
rc-service monitor-usb-dac start

# Persist files via LBU
lbu add /usr/bin/monitor-usb-dac
lbu add /etc/init.d/monitor-usb-dac
lbu commit -d
```

### 9. Beszel System Monitoring Agent
A lightweight, static binary monitoring agent is deployed to `/usr/bin/beszel-agent` managed by OpenRC (`/etc/init.d/beszel-agent`).

To configure and start:
1. Edit `/etc/conf.d/beszel-agent` (or set in `secrets.json` and run `deploy_beszel.py`):
   * **Push Mode:** Set `HUB_URL="https://..."` and `TOKEN="..."`
   * **Pull Mode:** Set `KEY="ssh-ed25519 ..."` and `PORT="45876"`
2. Start the service: `rc-service beszel-agent start`
3. Save changes: `lbu commit -d`

---

## 🛠️ System Maintenance & Troubleshooting

### 1. Service Control Command Cheatsheet

| Task | Command |
| :--- | :--- |
| **Check Kitchen Status** | `rc-service sendspin.boss status` |
| **Check Deck Status** | `rc-service sendspin.usb status` |
| **Check USB Monitor Status** | `rc-service monitor-usb-dac status` |
| **Check Beszel Agent Status**| `rc-service beszel-agent status` |
| **Restart Kitchen** | `rc-service sendspin.boss restart` |
| **Restart Deck** | `rc-service sendspin.usb restart` |
| **Restart USB Monitor** | `rc-service monitor-usb-dac restart` |
| **Restart Beszel Agent** | `rc-service beszel-agent restart` |
| **List Running Processes**| `ps w \| grep -E 'sendspin\|monitor-usb-dac\|beszel-agent'` |

### 2. Logs Inspection
Instance logs are saved in `/var/log/`. Review real-time logs using:
* **Allo Boss Logs:** `tail -f /var/log/sendspin.boss.log`
* **USB DAC Logs:** `tail -f /var/log/sendspin.usb.log`
* **USB Monitor Logs:** `tail -f /var/log/monitor-usb-dac.log`
* **Beszel Agent Logs:** `tail -f /var/log/beszel-agent.log`

### 3. Check Persistence (LBU Includes)
To see all files currently set to be backed up on the next `lbu commit`:
```bash
lbu list
```

To list what is *actually* saved inside the overlay `.apkovl.tar.gz` file on the boot SD card:
```bash
tar -tf /media/mmcblk0p1/*.apkovl.tar.gz | grep -E 'sendspin|init.d'
```

---

## 🧹 Housekeeping: Keeping the SD Card Clean

Since Alpine runs in RAM, avoid storing temporary files on the boot partition (`/media/mmcblk0p1`) to prevent wear and fill-up of the SD card.

### 1. Swap Space Check
Ensure no unnecessary swap is active:
```bash
# View active swaps
cat /proc/swaps

# Turn off swap files
swapoff -a
```
Remove any swap file lines in `/etc/fstab` to prevent re-enabling at boot, then delete any swap file leftovers on the SD card:
```bash
rm -f /media/mmcblk0p1/swapfile
```

### 2. Temp and Cache Directories
Clean pip and compiler caches on the SD card:
```bash
rm -rf /media/mmcblk0p1/tmp /media/mmcblk0p1/pip_cache
```

### 3. De-install Compiler Packages
If numpy or headers were compiled manually, remove the heavy build dependencies:
```bash
apk del build-base python3-dev
lbu commit -d
```


---

## 📡 Low-Latency Bluetooth → PipeWire ROC Architecture (Dual-Pi)

> [!NOTE]
> Zone names, services, Sendspin ports and ROC ports are defined in [`zones.toml`](zones.toml). The concrete values repeated below document the current install; change `zones.toml` and redeploy rather than editing them by hand.

To support remote Bluetooth Classic A2DP sources (phones, tablets, Google Nest Hub / Google Home) playing mixed with Sendspin out of either zone on `rack-media-player-pi` (`192.168.1.17`):

### 1. Receiver Pi (`192.168.1.17`, Diskless Alpine 3.24)
* **PipeWire Mixer (`pipewire-system`, `wireplumber-system`):** Runs headless at `48000 Hz` (`quantum = 256`) using `XDG_RUNTIME_DIR=/run/pipewire`.
* **Sendspin ALSA Virtual PCMs (`/etc/asound.conf`):**
  * `sendspin.boss` outputs to `zone_kitchen` (`alsa_output.boss` → `hw:CARD=BossDAC,DEV=0`).
  * `sendspin.usb` outputs to `zone_deck` (`alsa_output.usb` → `hw:CARD=A,DEV=0`, dynamically managed via `/etc/pipewire/pipewire.conf.d/20-usb-dac.conf` by `monitor-usb-dac`).
* **ROC Network Receivers (`roc-receivers`):**
  * **Kitchen Media:** UDP `10001` (source), `10002` (repair), `10003` (control) → `alsa_output.boss`.
  * **Deck Media:** UDP `10011` (source), `10012` (repair), `10013` (control) → `alsa_output.usb`.
* **Dashboard API:** `GET /api/roc/status` and `POST /api/roc/config` on `http://192.168.1.17` let the Source Pi synchronize `latency_ms` and `fec_code` (`disable` on wired Ethernet, `rs8m` on Wi-Fi). A change rewrites `/etc/roc-receivers.json`, regenerates `/etc/pipewire/roc-receivers.conf` and restarts `roc-receivers` (both zones drop audio for ~1 s); PipeWire and the Sendspin daemons are left alone. An identical request is a no-op and restarts nothing.

### 2. Source Pi (`rasp-03.local` / `192.168.1.187`, Debian 13 Trixie 64-bit)
* **Codebase:** `source/` (deployed via `.venv\Scripts\python.exe -u -m fleet deploy source`).
* **BlueZ + WirePlumber:** `Class = 0x200414` (Loudspeaker), `NoInputNoOutput` ("Just Works" SSP) gated by an on-demand 120s pairing window, SBC-XQ + AVRCP hardware volume.
* **PipeWire ROC Sink:** `bluespin.service` runs `pipewire -c ~/.config/pipewire/roc-sink.conf` (`libpipewire-module-roc-sink`), auto-links `bluez_input.*` nodes to `roc_sink`, and defaults to **Kitchen Media** (`192.168.1.17:10001`).
* **Web UI:** `http://rasp-03.local:8080/` (pairing controls, live status, zone switching, latency/FEC presets).

### 3. Home Assistant Integration
* Copy [ha/bluespin_roc_package.yaml](ha/bluespin_roc_package.yaml) to `/config/packages/bluespin_roc.yaml` (ensure `packages: !include_dir_named packages` is enabled in `configuration.yaml`) and add [ha/dashboard_card.yaml](ha/dashboard_card.yaml) to your dashboard for one-tap pairing, device management, zone selection, and live status.
