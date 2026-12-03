# BlueSpin ROC Source (source Pi package)

Turns a Pi with a Bluetooth adapter into an A2DP **sink** that forwards audio to
the receiver Pi over the ROC network protocol, with a small web dashboard on
port 8080.

```
phone ──A2DP──> bluez_input ──PipeWire link──> roc_sink ──ROC/UDP──> receiver
```

## Deploy

From the repository root:

```powershell
.venv\Scripts\python.exe -m fleet deploy source --yes
```

With multiple source Pis, keep one env file per Pi and select it explicitly:

```powershell
.venv\Scripts\python.exe -m fleet deploy source --env-file source/deploy/secrets.rasp-04.env --yes
```

`deploy_bt_source.py` and `deploy/deploy.sh` remain as wrappers around that
driver. Connection settings come from `deploy/secrets.env` (copy
`deploy/secrets.env.example`) or the file passed to `--env-file`:

| Key | Meaning |
| --- | --- |
| `PI_HOST`, `PI_PORT`, `PI_USER` | SSH target (default port 22, user `admin`) |
| `PI_PASSWORD` or `PI_SSH_KEY` | Authentication (password is also used for `sudo -S`) |
| `BLUESPIN_*` | Runtime configuration written to `/etc/bluespin/bluespin.env` |

## Runtime configuration (`BLUESPIN_*`)

| Variable | Default | Notes |
| --- | --- | --- |
| `BLUESPIN_NAME` | `BlueSpin <hostname>` | Bluetooth adapter alias |
| `BLUESPIN_WEB_PORT` | `8080` | Dashboard port |
| `BLUESPIN_RECEIVER_HOST` | `192.168.1.17` | Receiver Pi; also used to pick the uplink |
| `BLUESPIN_RECEIVER_WEB_PORT` | `80` | Receiver dashboard API port |
| `BLUESPIN_TARGET_ZONE` | `kitchen` | Zone id from `zones.toml` (`kitchen` or `deck`) |
| `BLUESPIN_ZONE_PRESETS` | generated | JSON map of zone ids to ROC ports, written by `fleet deploy source` |
| `BLUESPIN_LATENCY_PRESET` | `auto` | `auto` (100 ms Wi-Fi, 200 ms on weak Wi-Fi, 20 ms wired), `low` (20), `balanced` (40), `wifi` (80), `robust` (200) |
| `BLUESPIN_FEC_MODE` | `auto` | `auto` (`rs8m` Wi-Fi / `disable` wired), `disable`, `rs8m` |
| `BLUESPIN_ADAPTER` | auto | Pin the BlueZ controller (`hci1` or `/org/bluez/hci1`). Default: the USB adapter, else the first controller |
| `BLUESPIN_PAIRING_WINDOW_S` | `120` | Pairing window length, 5-3600 |
| `BLUESPIN_ALLOW_CONNECT` | `true` | Reject new Bluetooth connections when false |
| `BLUESPIN_SAMPLE_RATE`, `BLUESPIN_CHANNELS` | `48000`, `2` | Sink format; channel layouts 1-8 are supported |
| `BLUESPIN_DATA_DIR` | `/var/lib/bluespin` | Where `settings.json` lives |

Settings changed in the dashboard (zone, latency, FEC, allow-connect) are
persisted to `settings.json` and override the environment on the next start.

## Dashboard

`/api/status` and the web UI report the uplink used for ROC: interface and
whether it is Wi-Fi or Ethernet, and for Wi-Fi the SSID, band (2.4/5 GHz),
channel, signal in dBm and percent, plus the negotiated link rate; for Ethernet
the link speed. Values come from `nmcli` (cached scan, no forced rescan),
`/proc/net/wireless` for dBm, and `/sys/class/net/<iface>/speed`. Anything
unavailable renders as `—` instead of failing the page.

## Bluetooth controller
Bluetooth must run on the USB dongle so it does not share the Pi's Wi-Fi radio.
`install.sh` disables the onboard UART controller (`dtoverlay=disable-bt`) when
it sees a USB adapter and prints a reboot notice; until that reboot the UART
controller can still occupy `hci0`.

The app therefore does not assume `hci0`: at startup it inspects
`/sys/class/bluetooth/hci*`, prefers a controller on the USB bus, and reports
the choice as `bt_adapter` in `/api/status` and in the dashboard subtitle
(e.g. `BT hci0 (usb)`). Pin it with `BLUESPIN_ADAPTER=hci1` if a host ever
enumerates differently. `fleet doctor source-status` lists every controller and
its bus.

## Wi-Fi jitter and the ROC buffer

ROC tolerates jitter only up to the configured latency. Measured on this
network: the 3B+ sat on 5 GHz channel 44 at −71 dBm, and a 90 s ROC-sized ping
showed **0.17 % loss and 152 ms RTT spikes** (average 5 ms). A 100 ms buffer
starves on that and produces dropouts and artifacts.

- `auto` now chooses **200 ms** when `/proc/net/wireless` reports −67 dBm or
  weaker, and 100 ms otherwise.
- `robust` pins 200 ms explicitly; `wifi` (80 ms) is only for a strong link.
- Long term, prefer Ethernet or a stronger 5 GHz link. The 2.4 GHz AP is
  stronger here, but 2.4 GHz shares the band with Bluetooth and can trade an
  uplink stall for Bluetooth artifacts.

## Bluetooth audio stalls

A device can stay **paired and connected** while the A2DP stream disappears.
The web UI then shows `bt_connected: true`, `bt_streaming: false`,
`audio_level_pct: 0`, and `roc_linked: false`; `pw-dump` has no `bluez_input`
node. BlueZ usually logs one of:

```text
bluetoothd: profiles/audio/avdtp.c:avdtp_connect_cb() connect to ...: Connection refused (111)
bluetoothd: src/service.c:btd_service_connect() a2dp-sink profile connect failed ...: Protocol not available
wireplumber: spa.bluez5: Failed to release transport ... Method "Release" ... doesn't exist
```

The last line is a known PipeWire/BlueZ shutdown race and is a symptom, not the
cause. The useful discriminator is whether WirePlumber still has the A2DP
endpoints (`bluetoothd` logs `Endpoint registered: .../A2DPSink/sbc`) and whether
the remote device resolves services. If endpoints are registered and the remote
still refuses `A2DP`, the remote device is asleep or its Bluetooth audio stack is
stuck.

Recovery:

1. Wake/unlock the source device and make sure it is still using this Pi as its
   audio output.
2. Toggle its Bluetooth off/on, or reboot it.
3. On the Pi, try `bluetoothctl disconnect <MAC>` then
   `bluetoothctl connect <MAC>`.
4. If local state looks wedged, restart WirePlumber (`systemctl --user restart
   wireplumber`) or Bluetooth (`sudo systemctl restart bluetooth`), then
   reconnect.
5. If it still fails, remove the pairing on both sides and re-pair. On the Pi:
   `bluetoothctl remove <MAC>`, then open the pairing window in the web UI.

Prevention:

- `install.sh` enables WirePlumber `bluez5.auto-connect = [ a2dp_sink ]`, so a
  reconnect that only brings up the base link is retried for A2DP.
- Disable sleep/auto power-off on the source display when possible; a display
  that suspends its Bluetooth stack looks exactly like this.
- Use the Home Assistant fault/status entities to alert when the Pi is
  connected but not streaming.
- **Spinning-sink watchdog.** `libpipewire-module-roc-sink` can keep its process
  alive while failing every cycle (observed: 2 days at 55 % of one core, 8.2 M
  xruns, no audio). A healthy sink uses ~13 % while streaming. The app samples
  the sink's `/proc/<pid>/stat` CPU time every 5 s and respawns it after three
  consecutive samples above 35 %, so this recovers in ~15 s without a reboot.
- **Receiver sync heartbeat.** Every ~60 s the source re-posts its ROC settings
  to the receiver. Identical settings are a no-op there, but a receiver reboot
  tears down the ROC session; when the receiver answers again the sink is
  respawned and audio returns on its own.
- **Manual escape hatch.** The source UI has a *Restart Sink* button, and
  `POST /api/roc/restart` does the same. Use it if audio is silent while the UI
  says streaming and you do not want to wait for the watchdog.

## FEC

`disable` and `rs8m` are supported end to end. `ldpc` is intentionally **not**
offered: the ROC tools packaged for the receiver are not built with LDPC
support, so accepting it would only move the failure somewhere less obvious.

## Tests

```sh
python -m pytest
ruff check .
```

The suite stubs out PipeWire/BlueZ, so it runs on Windows and macOS too.
