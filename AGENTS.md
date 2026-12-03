# AGENTS.md — BlueSpin / Raspberry Pi Sendspin

Canonical working notes for anyone (human or agent) changing this repository.
Read this before editing. It supersedes `GEMINI.md` (deleted) and is more current
than `docs/WALKTHROUGH.md` where they disagree.

**Precedence when documents conflict:** code and live configuration win, then
this file, then `README.md`, then `docs/WALKTHROUGH.md`. `docs/CODE_REVIEW.md`,
`docs/plans/` and `docs/archive/` are historical snapshots, not current
instructions.

## 1. What this project is

One repository, four deployables:

| Deployable | Runs on | Entry point | Purpose |
| --- | --- | --- | --- |
| Receiver stack | Alpine Pi 3B (diskless, RAM) | `fleet deploy receiver` (bootstrap), `fleet deploy dashboard` | Two Sendspin zones behind PipeWire, plus ROC network receivers and a status/control dashboard |
| Source stack | Debian 13 Pi (`rasp-03`) | `fleet deploy source` | Bluetooth A2DP sink → PipeWire → ROC sender, with its own web UI |
| Home Assistant integration | Home Assistant | `custom_components/bluespin/` | HACS integration + `custom:bluespin-card` for every source Pi |
| Host tooling | Windows/Linux workstation | `fleet/` (`python -m fleet`) | SSH, provisioning, diagnostics shared by all of the above |

BlueSpin is the umbrella name: the source package is `bluespin_pi`, the HA
domain is `bluespin`, the product name is **BlueSpin ROC**.

## 2. Topology

```
phone ──A2DP──> source Pi (BlueSpin) ──ROC/UDP──> receiver Pi
                                                    ├─ ALSA ─> Boss DAC   (kitchen)
                                                    └─ ALSA ─> USB DAC    (deck)

Music Assistant ──mDNS/sendspin──> both receiver zones directly
Home Assistant ──mDNS _bluespin._tcp / HTTP :8080──> source Pi
```

## 3. Canonical facts

| Thing | Kitchen | Deck |
| --- | --- | --- |
| Receiver zone | `zone_kitchen` | `zone_deck` |
| ALSA hardware | Boss DAC, card 0 | Apple USB-C DAC, card 1 |
| Sendspin port / id | `8927` / `sendspin-boss` | `8928` / `sendspin-usb` |
| Sendspin name | `Kitchen Media Pi` | `Deck Media Pi` |
| OpenRC service | `sendspin.boss` | `sendspin.usb` |
| ROC UDP ports (source/repair/control) | `10001/10002/10003` | `10011/10012/10013` |

Other fixed values:

- Receiver host: `192.168.1.17` (`rack-media-player-pi`), dashboard on port 80.
- Source host: `rasp-03.local` / `192.168.1.187`, web UI on port 8080.
- Source runtime dir: `/opt/bluespin`; env file `/etc/bluespin/bluespin.env` (0600).
- HA integration domain: `bluespin`; mDNS service `_bluespin._tcp`; card URL
  `/bluespin/bluespin-card.js`.
- ROC FEC: `disable` on wired Ethernet, `rs8m` on Wi-Fi. `ldpc` is not built
  into the packaged ROC tools and must not be offered.

Zone names, services, Sendspin ports, ROC ports, ALSA cards and ROC defaults
live in **`zones.toml`**. Edit that file, run the tests, and deploy:
`fleet deploy receiver` renders `/etc/conf.d/sendspin.*` and
`/etc/pi-dashboard-zones.json`; `fleet deploy source` publishes
`BLUESPIN_ZONE_PRESETS`. Do not copy the matrix back into code or docs.
`tests/test_zones.py` fails if the receiver fallback, source presets or
`configure-roc-receivers` defaults drift from `zones.toml`.

## 4. Repository map (current)

| Path | What belongs here | Change here when… |
| --- | --- | --- |
| `receiver/dashboard_server.py` | Receiver HTTP server, status collection, ROC config writes | Adding receiver metrics, endpoints, dashboard controls |
| `receiver/templates/dashboard.html` | Dashboard HTML/CSS/JS (read from `/usr/share/pi-dashboard/` on the Pi) | Changing the UI |
| `receiver/system/` | OpenRC, PipeWire, WirePlumber, ALSA, cron and helper scripts, uploaded verbatim | Changing what the receiver runs at boot |
| `fleet/` | Host-side package: SSH/secrets, diagnostics, provisioning drivers | All host tooling changes |
| `fleet/zones.py` | Loads/validates `zones.toml`, shapes dashboard and source payloads | Changing the zone model |
| `zones.toml` | Single source of zone names, services, ports, ALSA cards and ROC defaults | Adding/changing a zone |
| `fleet/deploy/receiver.py` | Orchestrates `receiver/system/` plus packages, services and LBU | Changing receiver provisioning steps |
| `fleet/deploy/dashboard.py` | Dashboard deployment with syntax gate, health check, rollback, log cap | Changing dashboard deployment only |
| `fleet/deploy/beszel.py` | Beszel agent install/config on the receiver | Monitoring changes |
| `fleet/deploy/source.py` | Source deployment: upload `source/`, write env, run `install.sh` | Source provisioning |
| `fleet/doctor.py` | Read-only diagnostics and guarded maintenance (`status`, `source-status`, `logs`, `lbu`, `audio`, `roc`, `ports`, `clean`, `restart`, `commit`, …) | Adding diagnostics; prefer extending this over new one-off scripts |
| `fleet/pi.py` | Shared SSH/SFTP, secrets, host-key pinning, timeouts, dry-run | All host tooling changes |
| `doctor.py`, `deploy_*.py` | Thin compatibility wrappers around `fleet` | Keep working until the CLI is routine |
| `source/bluespin_pi/` | Source runtime (`app`, `config`, `network`, `bluetooth_manager`, `roc_transport`, `level_monitor`, `web_ui`, `templates/`) | Source behaviour |
| `source/scripts/install.sh` | BlueZ/PipeWire/systemd/Avahi setup on the source Pi | Source OS-level setup |
| `source/systemd/bluespin.service` | Source systemd unit (`/opt/bluespin/venv/bin/python -m bluespin_pi`) | Source service definition |
| `source/deploy/` | `secrets.env.example`, thin `deploy.sh` / `deploy.ps1` wrappers | Source credentials/deploy wrappers |
| `custom_components/bluespin/` | HA integration + card (HACS requires this exact path) | HA entities, services, discovery, card |
| `tests/` | Receiver dashboard, host-tool and HA API tests | — |
| `source/tests/` | Source package tests | — |
| `docs/home-assistant.md` | Current HA user guide (integration, card, services) | HA user-facing docs |
| `docs/plans/multi-device.md` | Historical multi-device design notes | Rarely; keep as history |
| `docs/archive/ha-yaml-package/` | Deprecated YAML package + warning | Do not install or extend |
| `docs/WALKTHROUGH.md` | Build/ops runbook and Alpine quirks | Deep operational detail |
| `docs/CODE_REVIEW.md` | Dated review + remediation status (§11) | History only |
| `README.md`, `AGENTS.md`, `LICENSE`, `assets/` | Front door, agent context, licence, icons | Docs/branding |

## 5. Commands

All host commands use the project virtualenv. Add `-u` for long-running deploys
so output streams.

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt

# Tests and lint (repo root)
.venv\Scripts\python.exe -m pytest
.venv\Scripts\python.exe -m ruff check .

# Source package (separate pytest config)
cd source; ..\.venv\Scripts\python.exe -m pytest; ..\.venv\Scripts\python.exe -m ruff check .

# Deploy (canonical)
.venv\Scripts\python.exe -u -m fleet deploy source --dry-run    # then --yes
.venv\Scripts\python.exe -u -m fleet deploy source --env-file source\deploy\secrets.rasp-04.env
.venv\Scripts\python.exe -u -m fleet deploy dashboard --check-only
.venv\Scripts\python.exe -u -m fleet deploy receiver            # new SD card only
.venv\Scripts\python.exe -u -m fleet deploy beszel --yes

# Diagnose
.venv\Scripts\python.exe -m fleet doctor status
.venv\Scripts\python.exe -m fleet doctor source-status
.venv\Scripts\python.exe -m fleet doctor source-status --env-file source\deploy\secrets.rasp-04.env

# Compatibility wrappers (still supported)
.venv\Scripts\python.exe -u deploy_bt_source.py --dry-run
.venv\Scripts\python.exe doctor.py status
```

CI (`.github/workflows/ci.yml`) runs ruff, `py_compile`/`compileall`, and both
pytest trees. Tests must pass on Windows: anything touching PipeWire, BlueZ,
ALSA, OpenRC or `lbu` must be stubbed or injected, never actually invoked.

## 6. Secrets

- Receiver: `secrets.json` → `PI_IP`, `PI_USERNAME`, `PI_PASSWORD`, optional
  `PI_SSH_KEY`, `DASHBOARD_PORT`, `BESZEL_*`.
- Source: `source/deploy/secrets.env` → `PI_HOST`, `PI_PORT`, `PI_USER`,
  `PI_PASSWORD`/`PI_SSH_KEY`, plus `BLUESPIN_*`. For multiple Pis, keep one
  file per Pi and pass `--env-file` to `fleet deploy source` and
  `fleet doctor source-*`.
- Both are gitignored. Never commit, print, log, or put a password on a command
  line (`ps` leaks it). `fleet/pi.py` feeds `sudo -S` over stdin for this reason.
- Host keys are pinned TOFU in a local, gitignored `known_hosts`; do not
  reintroduce `AutoAddPolicy`. Never commit the real file: it contains internal
  hostnames/IPs even though the keys themselves are public. A fresh clone
  recreates it on first connection.
- Only `BLUESPIN_*` keys are shipped to the source Pi.

## 7. Hard constraints

### Receiver (Alpine, diskless)

- The root filesystem is a tmpfs. Anything written to `/etc`, `/usr`, or `/var`
  is lost on reboot unless persisted with `lbu`.
- `lbu` excludes `/etc/init.d/` by default. Every new OpenRC script needs an
  explicit `lbu add /etc/init.d/<name>` **and** a `lbu commit -d`.
- Run `lbu commit` with `TMPDIR=/dev/shm` so the archive is not built in RAM-starved
  `/tmp`; the deploy scripts already do this.
- Multiple Sendspin instances must use OpenRC `supervise-daemon` (plain
  `start-stop-daemon` confuses the shared Python process) and the
  `start_pre()` default-route/IP wait; without it mDNS can advertise `127.0.0.1`.
- The Apple USB-C DAC only registers as card 1 while a 3.5 mm cable is plugged
  in. `monitor-usb-dac` owns starting/stopping `sendspin.usb`; do not remove it.
- Prefer precompiled Alpine packages (`py3-*`); no compiler toolchain or swap on
  the Pi. Keep the APK cache on the SD card.
- `/var/log/*.log` lives on tmpfs. Bounded tails and the
  `/etc/periodic/15min/cap-audio-logs` cron are load-bearing; never add unbounded
  log readers or unbounded logs.
- Config writes that survive a crash must be atomic (`.tmp` + `os.replace`) and
  keep a backup. ROC config changes restart `roc-receivers` and drop both zones
  for ~1 s; identical requests must be a no-op.
- Receiver owns ROC latency. Do not set `node.latency` on the source's PipeWire
  sink as well — it buffers the delay twice.
- Boot configuration lives in `receiver/system/`; the deployer uploads those
  files verbatim. Do not reintroduce shell heredocs in the driver.
- The dashboard is a single deployed script plus
  `/usr/share/pi-dashboard/dashboard.html`. A deploy must upload both and
  `lbu add /usr/share/pi-dashboard`; missing the template makes the service
  fail at import.

### Source (Debian)

- `bluespin.service` runs as a non-root user with `XDG_RUNTIME_DIR` and PipeWire
  user services; BlueZ runs system-wide.
- Pairing is gated by the app's time-boxed window (`BLUESPIN_PAIRING_WINDOW_S`,
  default 120 s); no permanent discoverable/pairable mode.
- BlueZ class `0x200414` and `NoInputNoOutput` ("Just Works") are intentional.
- FEC/latency presets are resolved from the uplink unless pinned; the source
  pushes only ROC settings to the receiver's `/api/roc/config`.
- `BLUESPIN_ZONE_PRESETS` is generated from `zones.toml` by `fleet deploy
  source`; do not hand-maintain a second zone list in the env file.
- Settings changed in the web UI are persisted atomically to
  `/var/lib/bluespin/settings.json` and override env on next start.
- Bluetooth must run on the USB dongle (`dtoverlay=disable-bt` turns the onboard
  UART controller off). Do not hardcode `hci0`: the app resolves a USB-bus
  controller at startup, honours `BLUESPIN_ADAPTER`, and reports `bt_adapter`.
- ROC latency is the jitter budget. `auto` is 100 ms on healthy Wi-Fi but 200 ms
  when `/proc/net/wireless` reports −67 dBm or weaker; `robust` pins 200 ms.
  A marginal 5 GHz link (measured −71 dBm, 152 ms RTT spikes) needs the larger
  buffer; do not lower it to "improve latency" on a weak link.

### Network and security

- Both HTTP control planes are unauthenticated by design and trusted-LAN only
  (`0.0.0.0:80` receiver, `0.0.0.0:8080` source). Never expose them to the
  internet; do not add auth without an explicit decision.
- Do not hardcode new IPs in the HA integration; use discovery, the configured
  entry host, or mDNS. The YAML package's hardcoded IPs are historical.
- All remote mutations go through `fleet/pi.py`: host-key pinning, timeouts,
  exit-code checks, `--dry-run` support, LF normalization.

### Repository hygiene

- `.gitattributes` forces LF for `*.sh`, `*.service`, `*.conf`, `*.py`; keep it
  that way. Uploads normalize line endings too.
- Exclude `__pycache__` from every upload and commit.
- `custom_components/bluespin/` must stay at the repository root (HACS custom
  repository layout). Do not move it under another folder.
- Keep the package name `bluespin_pi` and command `bluespin-pi` stable; the Pi's
  systemd unit and install paths depend on them.

## 8. Change workflow

1. **Read the relevant code and current docs.** If a doc claim looks wrong,
   verify against code before propagating it.
2. **Make the smallest coherent change.** Prefer extending `fleet/doctor.py`
   or `fleet/pi.py` over a new one-off script.
3. **Run both test suites and ruff** (see §5).
4. **Deploy with a dry run first**, then `--yes`; use `--check-only` where the
   driver supports it. Watch exit codes — the shared layer makes them fatal.
5. **Smoke-test on the Pi.** Receiver: dashboard `/api/health`, both zones
   playing, `doctor.py status`. Source: `doctor.py source-status`, pair a phone,
   audio reaches the target zone.
6. **Persist receiver changes:** `lbu add` new files (especially
   `/etc/init.d/*`), then `lbu commit -d`. A deploy that is not committed is
   lost on reboot.
7. **Update docs in the same change** when paths, commands, ports, or behaviour
   change: `README.md`, this file, `docs/WALKTHROUGH.md`,
   `docs/home-assistant.md`, `source/README.md` as applicable.

## 9. Testing and CI

- Root suite (`tests/`): dashboard parsing/API, fleet CLI, zone consistency,
  Markdown links, HA API client.
- Source suite (`source/tests/`): config resolution, ROC sink rendering,
  level metering, pairing window, aiohttp endpoints. PipeWire/BlueZ are stubbed.
- No test may require a Raspberry Pi, network access, or installed HA.
- New receiver endpoints and ROC/config writers need tests; new source
  pure functions need tests. `receiver/dashboard_server.py` and
  `roc_transport.py` are the highest-risk untested areas — add coverage when
  touching them.
- Ruff configs: root `ruff.toml`, source `source/pyproject.toml`. Both must
  pass.

## 10. Documentation rules

- Write for the next person who has never seen the Pi. Include the *why* for
  hardware quirks, not just the command.
- Use relative links and relative paths; never absolute `file:///C:/...` links.
- Do not claim behaviour you have not verified in code or on hardware. If
  something is planned, label it planned.
- One canonical explanation per topic: wiring/ports here and in `README.md`,
  deep runbook steps in `docs/WALKTHROUGH.md`, HA usage in
  `docs/home-assistant.md`, source configuration in `source/README.md`.
- `docs/CODE_REVIEW.md` is a dated snapshot. Its §11 records the remediation
  status; do not treat older sections as open work without checking the code.
- Branding assets live in `assets/` (`icon.png` for README/UI, larger
  `bluespin-icon.png` for store/social use).

## 11. Known pitfalls

- A fresh receiver deploy that starts `sendspin` before DHCP completes
  advertises loopback and disappears from Music Assistant — the `start_pre`
  gate exists for this.
- An unplugged Apple DAC makes `sendspin.usb` fail to bind; it is not a code bug.
- `lbu commit` can fail silently if `/tmp` is full; use `TMPDIR=/dev/shm`.
- Applying ROC settings restarts `roc-receivers`; avoid doing it mid-listening
  test unless a ~1 s dropout is acceptable.
- Killing a ROC sink can leave a stale `roc_sink` PipeWire node; the source's
  reconciler destroys leftovers, but check `pw-dump` if audio routes nowhere.
- A ROC sink can also stay **alive but spin**: no audio, `roc_linked: true`,
  and `pw-top` shows the `roc_sink` ERR column climbing into the millions with
  the process burning 50 %+ of a core. The source now respawns it on sustained
  CPU (3 × 5 s samples > 35 %, healthy is ~13 %), re-posts ROC settings every
  ~60 s to catch a receiver reboot, and exposes `POST /api/roc/restart` /
  the *Restart Sink* button. If audio is silent while the UI says streaming,
  check `pw-top -b -n 2` for that node first.
- A Bluetooth source can stay `Connected: yes` with no audio: no `bluez_input`
  node, `bt_streaming: false`, and BlueZ `a2dp-sink profile connect failed ...
  Protocol not available`. Check that endpoints are registered, then wake/re-pair
  the remote; the Pi-side recovery and prevention are in `source/README.md`.
- The source's audio level meter uses `pw-record` with `stream.capture.sink=true`;
  removing that flag silently returns 0 %.
- A dashboard deploy that forgets `/usr/share/pi-dashboard/dashboard.html`
  passes the syntax check but the service exits on import; the health check
  catches it and rolls back.
- The HA `rest:` YAML package is deprecated and archived under
  `docs/archive/ha-yaml-package/`; installing it alongside the integration
  creates duplicate entities. Remove it per `docs/home-assistant.md`.

## 12. Planned restructure

A multi-phase restructure is tracked in
[`docs/RESTRUCTURE_PLAN.md`](docs/RESTRUCTURE_PLAN.md).

**All phases landed:**

- `fleet/` host package + `python -m fleet` CLI; root `doctor.py` and
  `deploy_*.py` remain supported aliases.
- `receiver/` contains the dashboard, its template and the real `system/`
  payload tree.
- `source/` is the former `bt_source/`; package/CLI names stayed `bluespin_pi`
  and `bluespin-pi`.
- `zones.toml` is the single zone matrix, with consistency tests.
- Documentation lives under `docs/`, including the archived HA YAML package.
- CI has separate receiver+fleet, integration and source jobs; a Markdown link
  test guards the docs.

The remaining work is hardware verification (deploy/check-only and reboot
smoke tests). Update this file in the same change that moves code.
