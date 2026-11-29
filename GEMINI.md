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

* **[deploy_services.py](deploy_services.py):** Full Receiver Pi rebuild from scratch (`192.168.1.17`). Configures community repositories, installs PipeWire + WirePlumber + `roc-toolkit-libs`, sets up `zone_kitchen` / `zone_deck` ALSA PCMs and `roc-receivers` (`10001` Kitchen / `10011` Deck), deploys OpenRC multiplexed Sendspin services, registers LBU rules, and runs `lbu commit -d`. Day-to-day dashboard and diagnostics changes go through the two smaller drivers below instead.
* **[deploy_bt_source.py](deploy_bt_source.py):** Source Pi deployment script (`rasp-03.local`). Uploads `bt_source/` over SFTP (LF-normalized, `__pycache__` excluded), writes `/etc/bluespin/bluespin.env` (`0600`), and runs `bt_source/scripts/install.sh` to configure BlueZ (`Class = 0x200414`), WirePlumber `a2dp_sink`, PipeWire `module-roc-sink`, and `bluespin.service`.
* **[deploy_dashboard.py](deploy_dashboard.py):** Deploys `dashboard_server.py` as the `pi-dashboard` OpenRC service, with a syntax gate, a health check, and automatic rollback to `/usr/bin/pi-dashboard.prev`.
* **[pi_common.py](pi_common.py):** Shared SSH/SFTP layer for every driver: TOFU host-key pinning into `known_hosts`, exit-code checks, timeouts, LF normalization, `--dry-run` / `--yes`.
* **[doctor.py](doctor.py):** One diagnostic CLI replacing the old `inspect_*` / `check_*` / `cleanup_*` scripts (`status`, `logs`, `ports`, `lbu`, `apkovl`, `audio`, `roc`, `init`, `swap`, `clean`, `restart`, `commit`, `source-status`, `source-logs`).
* **[dashboard_server.py](dashboard_server.py):** Receiver-side dashboard on port 80: zone/pairing/ROC status, per-zone volume + mute, per-zone ROC latency/FEC editing, bounded log tails, LBU commit.
* **[bt_source/](bt_source):** BlueSpin ROC source package (BlueZ A2DP sink → PipeWire → ROC sender) with its own tests and `pyproject.toml`.
* **[ha/bluespin_roc_package.yaml](ha/bluespin_roc_package.yaml) & [ha/dashboard_card.yaml](ha/dashboard_card.yaml):** Home Assistant REST sensors, `rest_command`, `template` buttons/select, and Lovelace card to trigger Bluetooth pairing, switch Kitchen/Deck zones, and view live Source Pi status.

---

## 🤖 Directives for Future AI Sessions

When modifying the codebase or automating deployment tasks:
1. **Always Use Unbuffered Output:** Run scripts using the host's virtual environment with `-u`:
   ```powershell
   .venv\Scripts\python.exe -u deploy_bt_source.py --yes
   ```
2. **Never Miss LBU Commits:** Any script or configuration modified on the Pi MUST be followed by an explicit `lbu add` (if it is a new script/config) and `lbu commit -d`.
3. **Verify Audio Ports & ZeroConf IDs:**
   * Boss instance: Port `8927`, ID `sendspin-boss`, Name `Kitchen Media Pi`.
   * USB instance: Port `8928`, ID `sendspin-usb`, Name `Deck Media Pi`.
   * Do not overlap ports or IDs; doing so will cause socket binding and ZeroConf advertisements to crash.
