<p align="center">
  <img src="assets/icon.png" alt="BlueSpin logo" width="128" height="128">
</p>

# Raspberry Pi Sendspin

Multi-room audio over a Raspberry Pi 3B, split into two halves:

| Role | Hardware | Software | Purpose |
| --- | --- | --- | --- |
| **Receiver** | Pi 3B, diskless Alpine Linux, Allo Boss DAC (kitchen) + Apple USB-C DAC (deck) | `sendspin` daemons behind PipeWire, served by `roc-receivers` | Two independent Music Assistant zones: `zone_kitchen` (:8927) and `zone_deck` (:8928) |
| **Source** | Pi (`rasp-03`, Debian 13) + USB Bluetooth adapter | `bt_source/` (BlueSpin ROC) | Bluetooth A2DP sink → PipeWire → ROC sender, so any phone/tablet can feed the receiver |

```
phone ──A2DP──> source Pi (BlueSpin) ──ROC/UDP──> receiver Pi
                                                    ├─ ALSA ─> Boss DAC  (zone_kitchen)
                                                    └─ ALSA ─> USB DAC   (zone_deck)

Music Assistant ──mDNS/sendspin──> both receiver zones directly
```

## Quick start

Everything is driven from the host machine (Windows/Linux) with the project virtualenv:

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

Secrets live outside git:

- `secrets.json` – receiver: `PI_IP`, `PI_USERNAME`, `PI_PASSWORD`, optional `PI_SSH_KEY`, `DASHBOARD_PORT`, `BESZEL_*`.
- `bt_source/deploy/secrets.env` – source: copy `bt_source/deploy/secrets.env.example`; `PI_HOST`, `PI_USER`, `PI_PASSWORD`/`PI_SSH_KEY` plus `BLUESPIN_*`.

Common commands:

```powershell
.venv\Scripts\python.exe doctor.py status                # receiver overview
.venv\Scripts\python.exe doctor.py source-status         # source overview
.venv\Scripts\python.exe deploy_bt_source.py --yes       # deploy the Bluetooth source
.venv\Scripts\python.exe deploy_dashboard.py --yes       # deploy the receiver dashboard
```

`deploy_services.py` is the from-scratch receiver bootstrap (packages, PipeWire, sendspin, ROC, LBU rules) and is only needed on a new SD card. Day-to-day changes go through the two small drivers above, both of which support `--dry-run` and `--check-only`.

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
[`ha/README.md`](ha/README.md) for the card, services and per-device automations.

## What is where

| Path | Role |
| --- | --- |
| `dashboard_server.py` | Receiver dashboard + REST API (`/api/status`, `/api/logs`, `/api/roc/config`, `/api/action/*`) on port 80 |
| `custom_components/bluespin/` | Home Assistant integration (HACS custom repository) + Lovelace card |
| `bt_source/` | BlueSpin ROC source package (`bluespin_pi`), its `templates/dashboard.html`, tests and `pyproject.toml` |
| `pi_common.py` | Shared SSH/SFTP layer: host-key pinning, exit-code checks, timeouts, LF normalization |
| `doctor.py` | Diagnostics/maintenance CLI (status, logs, lbu, audio, roc, ports, swap, restart, commit) |
| `deploy_*.py` | Deployment drivers (`bt_source`, `dashboard`, `beszel`, full `services`) |
| `ha/` | Home Assistant package + Lovelace card |
| `WALKTHROUGH.md` | Full build/ops runbook, including the Alpine LBU quirks |
| `GEMINI.md` | Architecture constraints and repo map |
| `CODE_REVIEW.md` | Dated review with findings and the remediation punch list |

## Design notes

- The receiver boots from a **650 MB tmpfs root**: config writes are atomic, log tails are bounded, a 15-minute `cap-audio-logs` cron caps `/var/log/*`, and `/etc` changes are persisted with `lbu add` + `TMPDIR=/dev/shm lbu commit -d`.
- Both HTTP servers are **trusted-LAN only** – no authentication is implemented by design. Do not expose port 80/8080 beyond your network.
- ROC latency is auto-tuned from the source's uplink (100 ms Wi-Fi / 20 ms Ethernet) unless a preset is pinned; FEC is `rs8m` on Wi-Fi, `disable` on Ethernet. `ldpc` is intentionally unsupported (not built into the `roc-*` tools used here).
- Applying ROC settings only restarts `roc-receivers` when a value actually changed.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest        # receiver dashboard + host tools
cd bt_source; ..\.venv\Scripts\python.exe -m pytest
.venv\Scripts\python.exe -m ruff check .
```

CI (`.github/workflows/ci.yml`) runs both suites, `ruff`, and a `py_compile` pass.

## License

MIT – see [LICENSE](LICENSE).
