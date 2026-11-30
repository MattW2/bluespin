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
| `BLUESPIN_LATENCY_PRESET` | `auto` | `auto` (100 ms Wi-Fi / 20 ms wired), `low` (20), `balanced` (40), `wifi` (80) |
| `BLUESPIN_FEC_MODE` | `auto` | `auto` (`rs8m` Wi-Fi / `disable` wired), `disable`, `rs8m` |
| `BLUESPIN_PAIRING_WINDOW_S` | `120` | Pairing window length, 5-3600 |
| `BLUESPIN_ALLOW_CONNECT` | `true` | Reject new Bluetooth connections when false |
| `BLUESPIN_SAMPLE_RATE`, `BLUESPIN_CHANNELS` | `48000`, `2` | Sink format; channel layouts 1-8 are supported |
| `BLUESPIN_DATA_DIR` | `/var/lib/bluespin` | Where `settings.json` lives |

Settings changed in the dashboard (zone, latency, FEC, allow-connect) are
persisted to `settings.json` and override the environment on the next start.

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
