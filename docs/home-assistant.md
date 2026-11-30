# BlueSpin ROC for Home Assistant

One config entry per BlueSpin source Pi. Each Pi becomes its own device
(`BlueSpin Kitchen`, `BlueSpin Deck`, ...) with its own entities and card.

```
Pi (rasp-03) ──mDNS _bluespin._tcp──┐
Pi (rasp-04) ──mDNS _bluespin._tcp──┼──> config entries ──> devices ──> cards
Pi (...)     ──manual host──────────┘
```

The integration lives at the repository root in `custom_components/bluespin/`,
which is the layout HACS expects.

## Install with HACS (custom repository)

1. Make sure HACS is installed and you are logged into GitHub in Home Assistant.
2. **HACS → ⋮ (top right) → Custom repositories**.
3. Repository: `https://github.com/MattW2/bluespin`, Category: **Integration**,
   then **Add**.
4. Search HACS for **BlueSpin ROC** and choose **Download**.
5. **Restart Home Assistant** (Settings → System → Restart).
6. The card is optional; see [Dashboard card](#dashboard-card).

HACS installs into `config/custom_components/bluespin/`. Manual install is the
same: copy that folder from the repo and restart.

## Add a source Pi

**Automatic (mDNS):** the Pi advertises `_bluespin._tcp` once
`source/scripts/install.sh` has run. Home Assistant shows a **Discovered**
card under Settings → Devices & Services; choose **Configure** and confirm.

**Manual:** Settings → Devices & Services → **Add Integration** →
**BlueSpin ROC** → enter the host (`rasp-03.local` or the IP) and port (`8080`).

Repeat for every Pi. The integration uses the Pi's machine-id as the unique id,
so renaming the device or changing its DHCP lease does not create duplicates.
Polling defaults to every 5 s; change it per device under **Configure**.

## Entities per device

| Platform | Entities |
| --- | --- |
| sensor | status, connected device, paired devices (list attribute), audio level, ROC latency (+ preset/FEC/ports), codec, target zone, IP, version |
| binary_sensor | pairing window, Bluetooth connected, audio streaming, **ROC fault** |
| select | output zone, latency preset, FEC mode |
| switch | allow new connections |
| button | start/stop pairing, reconnect last, disconnect, forget all |

`ROC fault` turns on when the Pi reports a ROC error, or when it is streaming
but the PipeWire link/receiver sync is missing — the state that otherwise shows
as "everything is fine" while audio is silent.

## Dashboard card

The integration serves the card from `/bluespin/bluespin-card.js`.

1. Settings → Dashboards → **⋮ → Resources → Add resource**
   - URL: `/bluespin/bluespin-card.js`
   - Resource type: **JavaScript module**
2. Edit the dashboard → **Add card → Manual**:

```yaml
type: custom:bluespin-card
entity: sensor.bluespin_kitchen_status   # simplest: no ids to look up
title: Kitchen                           # optional
compact: false                           # true hides zone/latency/FEC
```

`device: <registry id>` also works if you prefer to key on the device
(Settings → Devices → BlueSpin Kitchen; the id is in the URL). With
`entity:`, the card resolves the device and finds all its entities, so the same
YAML works for every Pi — one card per device, no copying entity ids.

Without the custom card, an `entities` card created in the UI with the
**device filter** gives the same entities in two clicks.

## Services (automations)

All services take `device_id` (Settings → Devices → the Pi → the id in the URL):

```yaml
# Close the pairing window as soon as a phone connects
trigger:
  - platform: state
    entity_id: binary_sensor.bluespin_kitchen_connected
    to: "on"
action:
  - service: bluespin.stop_pairing
    data:
      device_id: 0f1e2d...

# Alert when the ROC path breaks
trigger:
  - platform: state
    entity_id: binary_sensor.bluespin_kitchen_fault
    to: "on"
action:
  - service: notify.mobile_app
    data:
      message: >-
        BlueSpin Kitchen ROC fault: {{ state_attr('binary_sensor.bluespin_kitchen_fault', 'error') }}
```

Full list: `bluespin.start_pairing` (`duration_s` optional), `stop_pairing`,
`reconnect`, `disconnect`, `forget_all`, `set_zone` (`zone`), `set_latency`
(`preset`), `set_fec` (`mode`), `allow_connect` (`enabled`).

## Multiple zones

The zone list is read from the Pi's `zone_options` (today `kitchen` and `deck`).
`fleet deploy source` publishes the zones defined in
[`zones.toml`](../zones.toml) as `BLUESPIN_ZONE_PRESETS`, so adding a zone and
redeploying updates the select in Home Assistant without an integration release.
Two source Pis must never target the **same** zone; the receiver has one ROC
listener per zone.

## Migrating from the YAML package

The old `bluespin_roc_package.yaml` (a single-device REST/template package) is
archived under
[`archive/ha-yaml-package/`](archive/ha-yaml-package/) and must not be installed.
Before installing the integration, delete it from
`configuration.yaml`/`packages/`, restart, and remove the old
`sensor.bluespin_roc_status` entities if they linger (Settings → Entities →
filter "bluespin"). Otherwise you will see duplicate sensors.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| "Cannot connect" when adding | `curl http://<pi>:8080/api/status` from another machine; `systemctl status bluespin` on the Pi |
| No discovery card | `avahi-browse -rt _bluespin._tcp` on a Linux host; `systemctl status avahi-daemon` on the Pi; mDNS must not be blocked between VLANs |
| Card missing from the picker | the resource URL is wrong or Home Assistant was not restarted after install; check Settings → Dashboards → Resources |
| Entities go unavailable | the Pi is off or the API is failing; the coordinator marks the device unavailable instead of showing stale values |
| Duplicate sensors | the legacy YAML package is still loaded (see above) |
