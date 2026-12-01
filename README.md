<p align="center">
  <img src="assets/icon.png" alt="BlueSpin logo" width="128" height="128">
</p>

# BlueSpin

**BlueSpin** (formerly Raspberry Pi Sendspin) turns Raspberry Pis into a
multi-room audio bridge: a diskless Alpine receiver with two independent
Sendspin zones, and a Debian Bluetooth source that forwards any phone or tablet
into those zones over ROC.

> **Repository layout:** host tooling lives in `fleet/`, the receiver dashboard
> and boot payloads in `receiver/`, the source package in `source/`, and
> `zones.toml` drives the zone matrix. The migration history is in
> [`docs/RESTRUCTURE_PLAN.md`](docs/RESTRUCTURE_PLAN.md); `AGENTS.md` is the
> canonical guide for contributors and agents.

## Roles

| Role | Hardware | Software | Purpose |
| --- | --- | --- | --- |
| **Receiver** | Pi 3B, diskless Alpine Linux, Allo Boss DAC (kitchen) + Apple USB-C DAC (deck) | `sendspin` daemons behind PipeWire, served by `roc-receivers` | Two independent Music Assistant zones: `zone_kitchen` (:8927) and `zone_deck` (:8928) |
| **Source** | Pi (`rasp-03`, Debian 13) + USB Bluetooth adapter | `source/` (BlueSpin ROC) | Bluetooth A2DP sink → PipeWire → ROC sender, so any phone/tablet can feed the receiver |
| **Home Assistant** | Home Assistant + HACS | `custom_components/bluespin/` | One config entry and `custom:bluespin-card` per source Pi |
| **Host tooling** | Windows/Linux workstation | `fleet/` (`python -m fleet`) | SSH provisioning, diagnostics and fleet maintenance |

```
phone ──A2DP──> source Pi (BlueSpin) ──ROC/UDP──> receiver Pi
                                                    ├─ ALSA ─> Boss DAC  (zone_kitchen)
                                                    └─ ALSA ─> USB DAC   (zone_deck)

Music Assistant ──mDNS/sendspin──> both receiver zones directly
Home Assistant ──mDNS _bluespin._tcp / HTTP :8080──> source Pi
```

## Quick start

Everything is driven from the host machine (Windows/Linux) with the project
virtualenv:

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

Secrets live outside git:

- `secrets.json` – receiver: `PI_IP`, `PI_USERNAME`, `PI_PASSWORD`, optional
  `PI_SSH_KEY`, `DASHBOARD_PORT`, `BESZEL_*`.
- `source/deploy/secrets.env` – source: copy
  `source/deploy/secrets.env.example`; `PI_HOST`, `PI_USER`,
  `PI_PASSWORD`/`PI_SSH_KEY` plus `BLUESPIN_*`. For multiple source Pis, keep
  one file per Pi (`secrets.rasp-03.env`, `secrets.rasp-04.env`, …) and select
  it with `--env-file`.
- `known_hosts` – local TOFU host-key pins. It is gitignored and recreated on
  first connection; do not commit it because it records internal hosts.

Common commands (canonical `fleet` CLI):

```powershell
.venv\Scripts\python.exe -m fleet doctor status           # receiver overview
.venv\Scripts\python.exe -m fleet doctor source-status    # source overview
.venv\Scripts\python.exe -m fleet deploy source --yes     # deploy the Bluetooth source
.venv\Scripts\python.exe -m fleet deploy source --env-file source\deploy\secrets.rasp-04.env --yes
.venv\Scripts\python.exe -m fleet deploy dashboard --yes  # deploy the receiver dashboard
```

`python -m fleet deploy receiver` is the from-scratch receiver bootstrap
(packages, PipeWire, sendspin, ROC, LBU rules) and is only needed on a new SD
card. Day-to-day changes go through the source/dashboard drivers, both of which
support `--dry-run` and `--check-only`. Add `-u` when running long deploys so
output streams. The old `doctor.py` and `deploy_*.py` commands remain as thin
compatibility wrappers.

## Receiver

- **Kitchen:** Allo Boss DAC, card 0, `sendspin.boss`, port 8927,
  ROC `10001-10003`.
- **Deck:** Apple USB-C DAC, card 1, `sendspin.usb`, port 8928, ROC
  `10011-10013`. The DAC only registers while a 3.5 mm cable is plugged in;
  `monitor-usb-dac` starts and stops the service accordingly.
- The dashboard at `http://<receiver>/` shows zone health, volume/mute, ROC
  latency/FEC, service logs, system metrics and LBU status. Its REST API lives
  under `/api/*` (`status`, `logs`, `roc/config`, `action/*`, `health`).

## Bluetooth source

- BlueZ A2DP sink (`Class 0x200414`, "Just Works" pairing behind a 120-second
  window) → PipeWire → `roc_sink` → receiver.
- Web UI at `http://<source>:8080/` for pairing, zone selection, latency/FEC
  presets, allow-connect and live status.
- Settings changed in the UI persist to `/var/lib/bluespin/settings.json` and
  override `BLUESPIN_*` environment values on restart.
- Zone presets are generated from `zones.toml` at deploy time and shipped as
  `BLUESPIN_ZONE_PRESETS`, so the source learns new zones without a code change.

## Home Assistant

The repo doubles as a HACS custom repository: the integration is at the
repository root in `custom_components/bluespin/`.

1. HACS → ⋮ → **Custom repositories** → `https://github.com/MattW2/bluespin`,
   category **Integration** → Add.
2. Install **BlueSpin ROC** from HACS and restart Home Assistant.
3. Settings → Devices & Services → **Add Integration** → **BlueSpin ROC**
   (or accept the mDNS discovery card).

Each source Pi becomes its own device with status, fault, audio level, zone /
latency / FEC selectors, pairing buttons and a `custom:bluespin-card`. See
[`docs/home-assistant.md`](docs/home-assistant.md) for the card, services and
per-device automations. The older YAML package is archived under
[`docs/archive/ha-yaml-package/`](docs/archive/ha-yaml-package/) and must not be
installed alongside the integration.

## What is where

| Path | Role |
| --- | --- |
| `receiver/dashboard_server.py` | Receiver dashboard + REST API (`/api/status`, `/api/logs`, `/api/roc/config`, `/api/action/*`) on port 80 |
| `receiver/templates/dashboard.html` | Dashboard UI, deployed to `/usr/share/pi-dashboard/dashboard.html` |
| `receiver/system/` | OpenRC, PipeWire, WirePlumber, ALSA, cron and helper-script payloads uploaded verbatim |
| `fleet/` | Host-side package: SSH/secrets (`pi.py`), diagnostics (`doctor.py`), provisioning (`deploy/*`) |
| `fleet/deploy/receiver.py` | Orchestrates `receiver/system/` plus packages, services and LBU persistence |
| `fleet/deploy/dashboard.py` | Receiver dashboard deployment with syntax gate, health check and rollback |
| `fleet/deploy/beszel.py` | Beszel agent installation and configuration |
| `fleet/deploy/source.py` | Source Pi deployment driver, including generated zone presets |
| `fleet/zones.py` | Loads and validates `zones.toml`; shapes receiver dashboard and source payloads |
| `zones.toml` | Single source of truth for zone names, services, ALSA cards, ports and ROC defaults |
| `custom_components/bluespin/` | Home Assistant integration (HACS custom repository) + Lovelace card |
| `source/` | BlueSpin ROC source package (`bluespin_pi`), web UI, systemd unit, installer, tests and `pyproject.toml` |
| `doctor.py`, `deploy_*.py` | Compatibility wrappers around `fleet` (old commands still work) |
| `tests/` | Receiver dashboard, fleet tooling, zones and HA API tests |
| `AGENTS.md` | Canonical contributor/agent guide: constraints, repo map, workflow |
| `docs/` | Runbook, Home Assistant guide, architecture plan, historical review and archived YAML |
| `assets/` | Project icons (`icon.png` for the README, `bluespin-icon.png` for larger use) |

### Documentation

| Document | Purpose |
| --- | --- |
| [`AGENTS.md`](AGENTS.md) | Canonical constraints, repo map and change workflow |
| [`docs/WALKTHROUGH.md`](docs/WALKTHROUGH.md) | Build/ops runbook, including Alpine/LBU quirks |
| [`docs/home-assistant.md`](docs/home-assistant.md) | HACS integration, card, services and automations |
| [`docs/RESTRUCTURE_PLAN.md`](docs/RESTRUCTURE_PLAN.md) | Layout decisions and phase status |
| [`docs/CODE_REVIEW.md`](docs/CODE_REVIEW.md) | Dated historical review and remediation status |
| [`docs/plans/multi-device.md`](docs/plans/multi-device.md) | Historical HA multi-device design notes |

## Design notes

- The receiver boots from a **650 MB tmpfs root**: config writes are atomic,
  log tails are bounded, a 15-minute `cap-audio-logs` cron caps `/var/log/*`,
  and `/etc` changes are persisted with `lbu add` + `TMPDIR=/dev/shm lbu commit -d`.
- Both HTTP servers are **trusted-LAN only** – no authentication is implemented
  by design. Do not expose port 80/8080 beyond your network.
- ROC latency is auto-tuned from the source's uplink (100 ms Wi-Fi / 20 ms
  Ethernet) unless a preset is pinned; FEC is `rs8m` on Wi-Fi, `disable` on
  Ethernet. `ldpc` is intentionally unsupported (not built into the `roc-*`
  tools used here). The receiver owns the end-to-end latency; the source does
  not add its own `node.latency`.
- Zone names, services, Sendspin ports, ROC ports and ALSA cards live in
  `zones.toml`. The receiver deploy renders `/etc/conf.d/sendspin.*` and the
  dashboard's zone list from it; the source deploy ships the same data as
  `BLUESPIN_ZONE_PRESETS`. Tests fail if the receiver defaults, source defaults
  or `configure-roc-receivers` drift.
- Applying ROC settings only restarts `roc-receivers` when a value actually
  changed; an identical request is a no-op.
- Receiver changes are not persistent until they are committed to the LBU
  overlay. A deploy that is not committed is lost on reboot.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest        # receiver, fleet, zones and HA API
cd source; ..\.venv\Scripts\python.exe -m pytest
.venv\Scripts\python.exe -m ruff check .
```

CI (`.github/workflows/ci.yml`) runs both suites, `ruff`, and a `py_compile` /
`compileall` pass. Tests run on Windows: hardware-facing code is stubbed.

## License

MIT – see [LICENSE](LICENSE).
