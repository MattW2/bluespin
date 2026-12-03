#!/usr/bin/env bash
set -euo pipefail

# Idempotent Raspberry Pi OS (Bookworm / Trixie) setup script for BlueSpin ROC Source.
# Run as root (sudo bash scripts/install.sh).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
INSTALL_DIR="/opt/bluespin"
DATA_DIR="/var/lib/bluespin"
ENV_DIR="/etc/bluespin"

echo "==> Installing system dependencies..."
apt-get update
apt-get install -y --no-install-recommends \
  bluez \
  pipewire \
  pipewire-audio \
  pipewire-pulse \
  pipewire-bin \
  libpipewire-0.3-modules \
  wireplumber \
  libspa-0.2-bluetooth \
  libroc0.4 \
  python3 \
  python3-venv

echo "==> Disabling Wi-Fi power saving for low-jitter UDP audio..."
if [ -d /etc/NetworkManager/conf.d ]; then
  cat >/etc/NetworkManager/conf.d/99-wifi-powersave-off.conf <<'EOF'
[connection]
wifi.powersave = 2
EOF
fi
if command -v iw >/dev/null 2>&1; then
  iw dev wlan0 set power_save off >/dev/null 2>&1 || true
elif [ -x /usr/sbin/iw ]; then
  /usr/sbin/iw dev wlan0 set power_save off >/dev/null 2>&1 || true
fi

echo "==> Disabling onboard UART Bluetooth if USB Bluetooth adapter is present..."
NEED_REBOOT=0
if lsusb | grep -qiE "bluetooth|2357:0604|0a12:0001|0bda:"; then
  for cfg in /boot/firmware/config.txt /boot/config.txt; do
    if [ -f "${cfg}" ] && ! grep -q "^dtoverlay=disable-bt" "${cfg}"; then
      echo "dtoverlay=disable-bt" >> "${cfg}"
      NEED_REBOOT=1
    fi
  done
  systemctl disable --now hciuart.service >/dev/null 2>&1 || true
  # The app drives whichever controller is USB (or BLUESPIN_ADAPTER); warn if the
  # overlay is only now enabled, because until the next boot the UART controller
  # may still take the hci0 slot.
  if [ "${NEED_REBOOT}" = "1" ]; then
    echo "    NOTE: disable-bt was just added; reboot the Pi so only the USB" \
         "adapter enumerates before relying on the Bluetooth link."
  fi
fi

echo "==> Unblocking Bluetooth RFKILL if set..."
rfkill unblock bluetooth || true

echo "==> Configuring /etc/bluetooth/main.conf for A2DP Sink + Just Works SSP..."
mkdir -p /etc/bluetooth
rm -f /etc/bluetooth/bluespin-override.conf

python3 - <<'PYEOF'
from pathlib import Path
import re

conf_path = Path("/etc/bluetooth/main.conf")
text = conf_path.read_text(encoding="utf-8") if conf_path.exists() else "[General]\n"
lines = text.splitlines()

desired = {
    "Class": "0x200414",
    "ControllerMode": "bredr",
    "DiscoverableTimeout": "0",
    "PairableTimeout": "0",
    "JustWorksRepairing": "always",
}

out = []
in_general = False
seen = set()

def flush_missing():
    for k, v in desired.items():
        if k not in seen:
            out.append(f"{k} = {v}")
            seen.add(k)

for line in lines:
    stripped = line.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        if in_general:
            flush_missing()
        in_general = stripped.lower() == "[general]"
        out.append(line)
        continue

    if in_general:
        matched = False
        for k, v in desired.items():
            if re.match(rf"^#?\s*{k}\s*=", stripped):
                if k not in seen:
                    out.append(f"{k} = {v}")
                    seen.add(k)
                matched = True
                break
        if matched:
            continue

    out.append(line)

if in_general:
    flush_missing()
elif not any(l.strip().lower() == "[general]" for l in out):
    out.append("[General]")
    flush_missing()

conf_path.write_text("\n".join(out) + "\n", encoding="utf-8")
PYEOF

echo "==> Disabling unused BlueZ sap/midi plugins..."
mkdir -p /etc/systemd/system/bluetooth.service.d
cat >/etc/systemd/system/bluetooth.service.d/override.conf <<'EOF'
[Service]
ExecStart=
ExecStart=/usr/libexec/bluetooth/bluetoothd --noplugin=sap,midi
EOF

echo "==> Configuring PipeWire 1024-sample quantum for low-xrun A2DP -> ROC..."
mkdir -p /etc/pipewire/pipewire.conf.d
cat >/etc/pipewire/pipewire.conf.d/10-bluespin-quantum.conf <<'EOF'
# Managed by BlueSpin ROC
context.properties = {
  default.clock.rate          = 48000
  default.clock.allowed-rates = [ 48000 ]
  default.clock.quantum       = 1024
  default.clock.min-quantum   = 512
  default.clock.max-quantum   = 2048
}
EOF

echo "==> Configuring WirePlumber for headless Bluetooth A2DP Sink..."
mkdir -p /etc/wireplumber/wireplumber.conf.d
cat >/etc/wireplumber/wireplumber.conf.d/50-bluespin-bluez.conf <<'EOF'
# Managed by BlueSpin ROC
wireplumber.profiles = {
  main = {
    monitor.bluez.seat-monitoring = disabled
  }
}

wireplumber.settings = {
  # Never fall back to a headset profile for a Bluetooth audio source.
  bluetooth.autoswitch-to-headset-profile = false
}

monitor.bluez.properties = {
  bluez5.roles = [ a2dp_sink ]
  bluez5.enable-sbc-xq = true
  bluez5.enable-msbc = false
  bluez5.enable-hw-volume = true
}

# If BlueZ brings up only the base link (or a partial set of profiles), ask it
# to connect the A2DP sink profile too. This is the documented workaround for
# devices that reconnect on the HFP/base path but leave audio silent.
monitor.bluez.rules = [
  {
    matches = [ { device.name = "~bluez_card.*" } ]
    actions = {
      update-props = {
        bluez5.auto-connect = [ a2dp_sink ]
      }
    }
  }
]
EOF

echo "==> Installing BlueSpin ROC into ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}" "${DATA_DIR}" "${ENV_DIR}"
rm -rf "${INSTALL_DIR}/app"
mkdir -p "${INSTALL_DIR}/app"
cp -r "${ROOT_DIR}/bluespin_pi" "${ROOT_DIR}/scripts" "${ROOT_DIR}/systemd" "${INSTALL_DIR}/app/"
cp "${ROOT_DIR}/pyproject.toml" "${INSTALL_DIR}/app/"

if [ ! -d "${INSTALL_DIR}/venv" ]; then
  python3 -m venv "${INSTALL_DIR}/venv"
fi
"${INSTALL_DIR}/venv/bin/pip" install --upgrade pip
"${INSTALL_DIR}/venv/bin/pip" install --no-cache-dir "${INSTALL_DIR}/app"

if [ ! -f "${ENV_DIR}/bluespin.env" ]; then
  cat >"${ENV_DIR}/bluespin.env" <<'EOF'
BLUESPIN_NAME=BlueSpin Kitchen
BLUESPIN_WEB_PORT=8080
BLUESPIN_RECEIVER_HOST=192.168.1.17
BLUESPIN_RECEIVER_WEB_PORT=80
BLUESPIN_TARGET_ZONE=kitchen
BLUESPIN_LATENCY_PRESET=auto
BLUESPIN_FEC_MODE=auto
BLUESPIN_PAIRING_WINDOW_S=120
BLUESPIN_ALLOW_CONNECT=true
BLUESPIN_DATA_DIR=/var/lib/bluespin
EOF
fi
chmod 0600 "${ENV_DIR}/bluespin.env"

echo "==> Publishing mDNS service for Home Assistant discovery..."
# Values come from the deployed env file so the TXT records match what the API
# reports. Do NOT `source` it: values may contain spaces (BLUESPIN_NAME) and it
# is not a shell script.
env_value() {
  sed -n "s/^$1=//p" "${ENV_DIR}/bluespin.env" 2>/dev/null | tail -n 1 | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}
BLUESPIN_NAME="$(env_value BLUESPIN_NAME)"
BLUESPIN_WEB_PORT="$(env_value BLUESPIN_WEB_PORT)"
BLUESPIN_TARGET_ZONE="$(env_value BLUESPIN_TARGET_ZONE)"
BLUESPIN_DEVICE_ID="$(env_value BLUESPIN_DEVICE_ID)"
DEVICE_ID="${BLUESPIN_DEVICE_ID:-$(cat /etc/machine-id 2>/dev/null || true)}"
if command -v avahi-daemon >/dev/null 2>&1 || [ -d /etc/avahi/services ]; then
  mkdir -p /etc/avahi/services
  cat >/etc/avahi/services/bluespin.service <<EOF
<?xml version="1.0" standalone='no'?><!--*-nxml-*-->
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h BlueSpin</name>
  <service>
    <type>_bluespin._tcp</type>
    <port>${BLUESPIN_WEB_PORT:-8080}</port>
    <txt-record>id=${DEVICE_ID}</txt-record>
    <txt-record>name=${BLUESPIN_NAME:-BlueSpin}</txt-record>
    <txt-record>zone=${BLUESPIN_TARGET_ZONE:-kitchen}</txt-record>
  </service>
</service-group>
EOF
  chmod 0644 /etc/avahi/services/bluespin.service
  systemctl enable avahi-daemon >/dev/null 2>&1 || true
  systemctl restart avahi-daemon || true
else
  echo "    avahi-daemon not installed; skipping mDNS (HA manual setup still works)"
fi

echo "==> Configuring linger & PipeWire user services..."
SERVICE_USER="${SUDO_USER:-admin}"
if id "${SERVICE_USER}" >/dev/null 2>&1; then
  SERVICE_UID="$(id -u "${SERVICE_USER}")"
  loginctl enable-linger "${SERVICE_USER}" || true
  usermod -aG bluetooth,audio,systemd-journal "${SERVICE_USER}" 2>/dev/null || true
  systemctl start "user@${SERVICE_UID}.service" || true
  systemctl --user -M "${SERVICE_USER}@" daemon-reload || true
  systemctl --user -M "${SERVICE_USER}@" restart pipewire.service pipewire-pulse.service wireplumber.service || true
else
  SERVICE_USER="root"
  SERVICE_UID="0"
fi
chown -R "${SERVICE_USER}:${SERVICE_USER}" "${DATA_DIR}"

echo "==> Installing and starting bluespin.service..."
sed -e "s|__SERVICE_USER__|${SERVICE_USER}|g" -e "s|__SERVICE_UID__|${SERVICE_UID}|g" \
  "${ROOT_DIR}/systemd/bluespin.service" >/etc/systemd/system/bluespin.service
systemctl daemon-reload
systemctl enable bluetooth bluespin
systemctl restart bluetooth
systemctl restart bluespin

echo "==> Done! Check status with: systemctl status bluespin"
