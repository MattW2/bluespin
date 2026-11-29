# Project Metadata & Development Reference (GEMINI.md)

This document outlines the current state, project goals, technical methodologies, and critical constraints for future AI sessions or developers working on the Raspberry Pi Sendspin project.

---

## 🎯 Project Goals

The objective of this project is to turn a single **Raspberry Pi 3B** running a lightweight, diskless **Alpine Linux** installation into a dual-zone multi-room audio receiver using the `sendspin` client daemon. 

The targets are:
1. **Kitchen Media Pi (Allo Boss DAC):** High-quality I2S audio output.
2. **Deck Media Pi (Apple USB-C DAC):** Convenient, compact USB-C dongle output.

Both zones must run concurrently, auto-start on boot, register automatically with the **Music Assistant** server via Zeroconf/mDNS under their respective names, and survive system reboots (persisted on a RAM-based diskless Alpine Linux partition).

---

## 🏗️ Technical Methodologies & Constraints

### 💾 1. Diskless Alpine Linux State Persistence
* **RAM Disk Operation:** Alpine Linux runs entirely from a RAM disk. Modifications to the filesystem are lost on reboot unless explicitly persisted to the SD card.
* **APK Package Cache:** We configure Alpine's local package cache on the SD card (`setup-apkcache /media/mmcblk0p1/cache`). APKs are fetched, cached on the SD card, and reinstalled automatically on boot to avoid heavy network downloads or bloated RAM overlay size.
* **LBU Backups:** The local backup overlay utility (`lbu`) packages custom filesystem additions into `localhost.apkovl.tar.gz` on the SD card.
* > [!IMPORTANT]
  > **OpenRC Exclusion Gotcha:** By default, `lbu` ignores `/etc/init.d/`. Therefore, any custom init scripts created directly in `/etc/init.d/` will vanish on reboot. To resolve this, they must be explicitly tracked using `lbu add /etc/init.d/<script>` before running `lbu commit -d`.

### 🔀 2. OpenRC Daemon Multiplexing
* **PID Resolution Conflict:** Both instances of `sendspin` are executed via `/usr/bin/python3 /usr/bin/sendspin`. Standard OpenRC `start-stop-daemon` matching will confuse the processes and refuse to launch or manage them separately.
* **Solution:** Use OpenRC's native `supervise-daemon` (`supervisor="supervise-daemon"` in the service script).
* **Multiplexing Structure:**
  * **Base script:** `/etc/init.d/sendspin`
  * **Symlinks:** `/etc/init.d/sendspin.boss` and `/etc/init.d/sendspin.usb`
  * **Config files:** `/etc/conf.d/sendspin.boss` and `/etc/conf.d/sendspin.usb`
* **Boot-Time Network Readiness Gate:** In `/etc/init.d/sendspin`, a `start_pre()` hook waits up to 300 seconds for an active default route and non-loopback IP before starting the daemon. This prevents a race condition on power outage recoveries where the fast-booting Pi starts before the router issues DHCP, which would otherwise cause `aiosendspin` to register mDNS under `127.0.0.1` and become undiscoverable.

### 🎧 3. Audio hardware Impedance Load Detection
* > [!WARNING]
  > **Apple USB-C Dongle Detection:** The Apple USB-C to 3.5mm DAC will not register as an ALSA card (`card 1`) unless a physical 3.5mm cable is plugged into its audio jack. If it's unplugged, the OS ignores the hardware, and the `sendspin.usb` service will crash because audio card `1` does not exist.

### 🧹 4. Lightweight SD Card Housekeeping
* **Compile-Free RAM:** Compiling Python packages (like `numpy` or `pillow`) from source on a Raspberry Pi 3B requires heavy swap files and creates large build footprints. We avoid this by installing precompiled packages from Alpine's `community` repository (e.g. `py3-numpy`, `py3-pillow`) and keep compiler tools (`build-base`, `python3-dev`) off the Pi.
* **Swap Space Removal:** All temporary virtual swap space has been disabled and cleaned up from the boot media `/media/mmcblk0p1/swapfile` to prevent SD card wear and conserve partition space.

### 📊 5. Monitoring via Beszel Agent
* The lightweight static binary `beszel-agent` is deployed to `/usr/bin/beszel-agent` and supervised by OpenRC (`/etc/init.d/beszel-agent`).
* Configurations are managed via `/etc/conf.d/beszel-agent` (or via `deploy_beszel.py`).

---

## 📂 Project Repository Map

Use this map to find script tools in this repository:

* **[deploy_services.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/deploy_services.py):** Main Receiver Pi deployment script (`192.168.1.17`). Configures community repositories, installs PipeWire + WirePlumber + `roc-toolkit-libs`, sets up `zone_kitchen` / `zone_deck` ALSA PCMs and `roc-receivers` (`10001` Kitchen / `10011` Deck), deploys OpenRC multiplexed Sendspin services, registers LBU rules, and runs `lbu commit -d`.
* **[deploy_bt_source.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/deploy_bt_source.py):** Source Pi deployment script (`rasp-03.local`). Uploads `bt_source/` (excluding `secrets.env`), writes `/etc/bluespin/bluespin.env` (`0600`), and runs `bt_source/scripts/install.sh` to configure BlueZ (`Class = 0x200414`), WirePlumber `a2dp_sink`, PipeWire `module-roc-sink`, and `bluespin.service`.
* **[ha/bluespin_roc_package.yaml](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/ha/bluespin_roc_package.yaml) & [ha/dashboard_card.yaml](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/ha/dashboard_card.yaml):** Home Assistant REST sensors, `rest_command`, `template` buttons/select, and Lovelace card to trigger Bluetooth pairing, switch Kitchen/Deck zones, and view live Source Pi status.
* **[deploy_beszel.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/deploy_beszel.py):** Automated deployment script for Beszel Agent. Downloads static armv7 binary, configures OpenRC service `/etc/init.d/beszel-agent`, synchronizes credentials from `secrets.json`, registers LBU rules, and starts the service.
* **[cleanup_pi.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/cleanup_pi.py):** Automated cleanup script that turns off virtual swaps, edits `/etc/fstab`, and deletes residual swap files/temporary caches on the boot SD card.
* **[inspect_boot.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/inspect_boot.py) / [check_status.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/check_status.py):** Runs remote ssh-status diagnostics, checks logs, and lists running processes for validation.
* **[inspect_lbu_config.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/inspect_lbu_config.py) / [inspect_apkovl.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/inspect_apkovl.py) / [check_archive.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/check_archive.py):** Inspects LBU configurations, tracked files, and the contents of the final backup archive.
* **[list_devices.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/list_devices.py) / [test_boss.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/test_boss.py) / [check_boss_details.py](file:///c:/Users/mwass/Documents/Projects/RaspberryPi%20Sendspin/check_boss_details.py):** ALSA diagnostic utility scripts.

---

## 🤖 Directives for Future AI Sessions

When modifying the codebase or automating deployment tasks:
1. **Always Use Unbuffered Output:** Run scripts using the host's virtual environment with `-u`:
   ```powershell
   .venv\Scripts\python.exe -u deploy_services.py
   ```
2. **Never Miss LBU Commits:** Any script or configuration modified on the Pi MUST be followed by an explicit `lbu add` (if it is a new script/config) and `lbu commit -d`.
3. **Verify Audio Ports & ZeroConf IDs:**
   * Boss instance: Port `8927`, ID `sendspin-boss`, Name `Kitchen Media Pi`.
   * USB instance: Port `8928`, ID `sendspin-usb`, Name `Deck Media Pi`.
   * Do not overlap ports or IDs; doing so will cause socket binding and ZeroConf advertisements to crash.
