# Multi-device Home Assistant plan (BlueSpin source Pis)

> **Historical planning document.** The integration is implemented; current
> usage lives in [`../home-assistant.md`](../home-assistant.md).

Status: **phases 0-3 implemented** (2026-11-29) and documented in `docs/home-assistant.md`;
phase 5 (more receiver zones) is still future work. The integration lives in
`custom_components/bluespin/` so HACS can install it from this repository.

Goal: any number of BlueSpin source Pis ("BlueSpin Kitchen", "BlueSpin Deck", ...)
should each appear in Home Assistant as **one device with its own entities and its
own dashboard card**, discoverable without hand-editing YAML per Pi.

---

## 1. Why the current setup is single-device

`docs/archive/ha-yaml-package/bluespin_roc_package.yaml` is a package built around one Pi:

| Limitation | Where |
| --- | --- |
| One REST poll target | `resource: !secret bluespin_source_url` (line 16) |
| Fixed `unique_id`s on every template entity (`bluespin_roc_status`, `bluespin_roc_fault`, `bluespin_roc_button_*`, ...) | whole file |
| Commands derive their URL from that one status sensor | `state_attr('sensor.bluespin_roc_status', 'ip_address')` in every `rest_command` |
| Card lists fixed entity IDs | `docs/archive/ha-yaml-package/dashboard_card.yaml` |
| No device registry entry, so entities are not grouped under a device in the UI | — |
| No discovery: a new Pi needs a new secret, a new package, and unique naming by hand | — |

Copying the package for a second Pi fails immediately: duplicate `unique_id`s are
rejected by HA and the entity IDs collide.

## 2. Target architecture

A small **custom integration** (`custom_components/bluespin`) plus mDNS
advertisement on the Pi. The integration owns one config entry per source Pi and
uses HA's device registry, so:

- `BlueSpin Kitchen` and `BlueSpin Deck` are two devices,
- entities are named automatically (`sensor.bluespin_kitchen_status`,
  `binary_sensor.bluespin_deck_fault`, ...),
- one card definition works for every device because it takes a `device_id`,
- adding a Pi is "HA discovers it → Configure → done".

```
Pi (rasp-03) ── mDNS _bluespin._tcp ──> HA zeroconf flow ──> config entry
      └── GET /api/status (5 s poll) ──> DataUpdateCoordinator ──> entities
      └── POST /api/... (services)  <── device-targeted service calls
```

### 2.1 Source Pi additions (small, no behaviour change)

1. **Stable identity** in `GET /api/status`:
   - `device_id`: `/etc/machine-id` (already present: `2598183a…`), fallback to a
     generated UUID stored in `settings.json`.
   - `hostname`, `model` ("BlueSpin ROC Source"), `api_version` (1),
     `zone_options` (["kitchen", "deck"]) so the HA select is API-driven.
2. **mDNS service** `/etc/avahi/services/bluespin.service` (Avahi is already
   running on the source Pi, `/etc/avahi/services/` is empty):

   ```xml
   <?xml version="1.0" standalone='no'?><!--*-nxml-*-->
   <!DOCTYPE service-group SYSTEM "avahi-service.dtd">
   <service-group>
     <name replace-wildcards="yes">%h BlueSpin</name>
     <service>
       <type>_bluespin._tcp</type>
       <port>8080</port>
       <txt-record>id=2598183ac46d4e769988ba1f915e2700</txt-record>
       <txt-record>name=BlueSpin Kitchen</txt-record>
       <txt-record>zone=kitchen</txt-record>
       <txt-record>version=0.2.0</txt-record>
     </service>
   </service-group>
   ```

   Written by `source/scripts/install.sh` from the env file (template the four
   TXT values), then `systemctl restart avahi-daemon`.

### 2.2 Integration layout

```
ha/custom_components/bluespin/
├── manifest.json          # domain, config_flow, zeroconf: ["_bluespin._tcp.local."]
├── __init__.py            # entry setup, coordinator, device-targeted services
├── config_flow.py         # user step (host) + zeroconf step (TXT), unique_id=device_id
├── coordinator.py         # DataUpdateCoordinator, 5 s poll, UpdateFailed -> unavailable
├── const.py
├── sensor.py              # status, connected device, paired count+list, audio level,
│                          #   latency (+preset/fec attrs), codec, target zone
├── binary_sensor.py       # pairing_active, connected, streaming, fault (problem)
├── select.py              # output_zone, latency_preset, fec_mode
├── switch.py              # allow_connect
├── button.py              # start/stop pairing, reconnect, disconnect, forget_all
├── services.py            # bluespin.* services with a device_id field
├── diagnostics.py         # raw /api/status dump
└── strings.json
ha/custom_components/bluespin/frontend/bluespin-card.js   # optional custom card
```

Key decisions:

- **Identity**: `unique_id = device_id` from the API (not the IP, not the
  hostname), so DHCP changes and renames do not create duplicate devices.
- **Naming**: `has_entity_name = True`, `DeviceInfo(manufacturer="BlueSpin",
  model="ROC Source", name=friendly_name, sw_version=version,
  configuration_url=f"http://{host}:8080/")`. HA then produces
  `sensor.bluespin_kitchen_status`, `sensor.bluespin_deck_audio_level`, ...
- **Availability**: coordinator raises `UpdateFailed` on timeout/connection error,
  so an unplugged Pi greys out instead of showing stale data.
- **Services**: register `bluespin.start_pairing` etc. with a `device_id` field
  (not an entity service), so automations can say "start pairing on the Deck Pi".
  Look up the config entry via the device registry and POST to that Pi.
- **Validation of the audio fabric**: if two config entries report the same
  `roc_target_zone`, raise a repair/warning — two senders into one ROC zone
  corrupt the stream.

### 2.3 Per-device dashboard card

Preferred: ship `custom:bluespin-card` with a single parameter:

```yaml
type: custom:bluespin-card
device: 6f0c...        # or entity: sensor.bluespin_kitchen_status
title: Kitchen         # optional override
compact: false         # hide the ROC editors on a wall tablet
```

It resolves the device's entities from the registry (`hass.entities`/`hass.devices`),
so the same card works for every Pi and survives renames. It mirrors the Pi's own
dashboard: status, level bar, pairing code, zone/latency/FEC selectors, buttons.

Fallback without any custom JS: an `entities` card created in the UI with the
device filter (HA 2024.2+ lets you add all entities of one device in one click),
or `auto-entities` filtered by `integration: bluespin` + `device:`.

## 3. Phased delivery

| Phase | Work | Acceptance | Effort |
| --- | --- | --- | --- |
| **0. Identity + discovery** ✅ | API fields (`device_id`, `hostname`, `model`, `zone_options`, `api_version`); Avahi service file in `install.sh`; unit test for the new payload; deploy | `avahi-browse -rt _bluespin._tcp` lists the Pi with TXT records; `/api/status` carries `device_id` | 0.5 d |
| **1. Integration, read-only** ✅ | manifest, config flow (manual + zeroconf), coordinator, sensor/binary_sensor, diagnostics, device registry | Two Pis added as two devices; entity IDs prefixed by name; restart HA keeps IDs; powering a Pi off makes entities unavailable | 1 d |
| **2. Controls** ✅ | select/switch/button, device-targeted services, zone-conflict check, fault entity | Each card controls only its own Pi; zone switch changes that Pi's `roc_target_zone`; unavailable Pi rejects calls cleanly | 1 d |
| **3. Card** ✅ | `bluespin-card.js`, sample dashboard, `hacs.json` | Two cards side by side, identical markup, no hardcoded entity IDs | 0.5 d |
| **4. Docs + migration** ✅ | `docs/home-assistant.md`, deprecate the YAML package, automations per device (close pairing when a device connects, notify on fault) | A fresh HA can add both Pis from the UI in under 5 minutes | 0.5 d |
| **5. Beyond two zones** (only if >2 sources) | Receiver-side zone registry (ports + ALSA target per zone), new `zone_*` instances, source `ZONE_PRESETS` grown to match | A third source Pi targets its own zone without touching the other two | 1–2 d |

Phases 0–1 are independent of the receiver; phase 5 is only needed when the
number of source Pis exceeds the two receiver zones that exist today
(`zone_kitchen` 10001-10003, `zone_deck` 10011-10013).

## 4. Interim option (if you want two devices before the integration)

A generator script keeps the YAML approach but removes the copy-paste:

```
python scripts/ha_add_device.py --name "BlueSpin Deck" --host rasp-04.local --zone deck
  -> ha/bluespin_deck.yaml   (package with bluepin_deck_* unique_ids + rest entry)
  -> ha/cards/bluespin_deck.yaml
  -> prints the secrets.yaml line to add: bluespin_deck_url: "http://rasp-04.local:8080/api/status"
```

Cost ~2 h, gives real per-device entities and cards, but no discovery, no device
registry grouping, and every new field still needs regenerating. Treat it as a
bridge, not the destination.

## 5. Risks / decisions to confirm

1. **HA minimum version**: `has_entity_name`/device filtering need 2023.x+;
   target 2024.2+ and state it in `manifest.json`? (No such key; document in
   README.) `DataUpdateCoordinator` and `async_forward_entry_setups` are stable.
2. **No API authentication** (by design). The integration talks plain HTTP on the
   LAN; discovery advertises on the same LAN. Document "do not expose 8080".
3. **Unique ID source**: `/etc/machine-id` is stable per install but changes on a
   re-image. A re-imaged Pi would appear as a new device; acceptable, and the
   config flow can offer "replace existing entry for this host".
4. **Zone collisions**: two source Pis sending into one ROC zone corrupt audio.
   The integration warns; the receiver dashboard already lists zone keys.
5. **YAML migration**: users must delete `docs/archive/ha-yaml-package/bluespin_roc_package.yaml` and its
   old entities before adding the integration, or they will see duplicate
   sensors. Phase 4 ships a one-page migration note.
6. **HACS**: keep the integration importable both via copy (`custom_components/`)
   and, if wanted, as a dedicated HACS repo later. Do not block phase 1 on HACS.

## 6. Definition of done

- Adding a second source Pi needs no YAML edits and no restarts.
- Each Pi shows one device with a status/fault/level card in HA.
- Controlling one device from its card never touches the other.
- `README.md` / `docs/home-assistant.md` explain discovery, the zone-per-Pi rule, and the
  legacy-package migration.
