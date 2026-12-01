# Code Review — RaspberryPi Sendspin

> **Historical document.** This review was written before the `fleet/`,
> `receiver/`, `source/` and `zones.toml` restructure. File paths and line
> numbers below refer to the old layout; use [`AGENTS.md`](../AGENTS.md) and the
> rest of [`docs/`](.) for current instructions. Section 11 records the
> remediation status at the time.

**Date:** 2026-11-29
**Scope:** Full read-only review of the repository. **No code was changed.**
**Verified baseline:** `git status` clean (7 commits). `pytest` in `bt_source/` → **7 passed in 5.65s**. `.gitattributes` forces LF for `*.sh` / `*.service` / `*.conf` / `*.py` (confirmed 0 CRLF bytes in `install.sh`, `deploy.sh`, `bluespin.service`, `pyproject.toml`). `secrets.json` and `bt_source/deploy/secrets.env` exist on disk with live values but are correctly gitignored and absent from the git index (verified with `git ls-files` / `git check-ignore`).

---

## 1. What this project is

Two Raspberry Pi host stacks plus a Windows-side control layer:

| Component | Role | Size |
|---|---|---|
| `dashboard_server.py` | Receiver Pi (Alpine, diskless) status dashboard + control API, deployed to `/usr/bin/pi-dashboard` | 1,623 lines |
| `bt_source/bluespin_pi/` | Source Pi (Debian) — BlueZ A2DP sink → PipeWire ROC network sender + web UI + HA API | ~1,280 lines |
| `deploy_services.py`, `deploy_beszel.py`, `deploy_dashboard.py`, `deploy_bt_source.py` | Paramiko-driven fleet provisioning | ~1,030 lines |
| 13 × `inspect_*` / `check_*` / `cleanup_*` / `rpi_setup.py` | One-off SSH diagnostics | ~900 lines |
| `ha/bluespin_roc_package.yaml`, `ha/dashboard_card.yaml` | Home Assistant REST sensors, buttons, Lovelace card | 210 lines |
| `WALKTHROUGH.md`, `GEMINI.md` | Ops runbook + agent context | — |

**Overall assessment:** solid systems thinking, genuinely thoughtful about the hard parts (diskless persistence via `lbu`, OpenRC multiplexing, boot-time DHCP race, Apple DAC jack detection). The weaknesses are **duplication, an unauthenticated control plane, one dead subsystem, doc-vs-code drift, and no CI/tests outside `bt_source`**.

---

## 2. 🔴 Confirmed bugs

### 2.1 The audio level meter is permanently dead — `LevelMonitorService` is never started
`bluespin_pi/app.py:29` constructs it and `app.py:56` stops it, but `app.py:34-39` (`start()`) starts only `roc`, `bt`, and `web`. **There is no `await self.level_monitor.start()` anywhere in the repo.**

*Effect:* the meter bar at `bluespin_pi/web_ui.py:64` / `web_ui.py:157` always renders 0%. A feature that exists, is unit-tested (`compute_rms_percent`), and is wired end-to-end except for one line.

*Fix:* add `await self.level_monitor.start()` in `BlueSpinApp.start()`.

### 2.2 Web UI advertises latency values the code never produces
- `bluespin_pi/config.py:128` — auto mode on Wi-Fi resolves to **100 ms**
- `bluespin_pi/web_ui.py:99` — dropdown label says **"Auto (20ms Eth / 60ms Wi-Fi)"**
- `bluespin_pi/config.py:243` — `AppStatus.roc_effective_latency_ms` defaults to **60**
- `bt_source/tests/test_bluespin_roc.py:60` — asserts **100**, so the suite proves the UI label is wrong

Three different numbers for one setting.

### 2.3 The computed latency never reaches the source PipeWire config
`apply_and_reload` computes `latency_ms` (`roc_transport.py:150`), but `render_roc_sink_conf` (`roc_transport.py:23-69`) **does not accept a latency parameter** — it hardcodes `node.latency = "1024/48000"` at line 62, and `audio.rate = 48000` / `audio.channels = 2` at lines 59-60, ignoring `config.sample_rate` and `config.channels`. A "latency preset" only changes the **receiver** half (via `POST /api/roc/config`), while the UI shows "Effective Latency" as if it applied to both ends.

### 2.4 A crashed PipeWire ROC sink is never restarted
`_restart_roc_proc` gives up on early exit (`roc_transport.py:184-191`). `_watch_loop` (`roc_transport.py:296-302`) only calls `_reconcile_links()` — it never checks `self._proc.returncode`. If the sink process dies after the 0.35 s startup check, Bluetooth audio goes silent permanently and nothing in the UI says why. `roc_last_error` is set only at start time (`roc_transport.py:186`, `:195`) and is **never displayed** in the web UI or the HA card.

### 2.5 Unhandled `OSError` in `detect_outbound_interface`
`config.py:63` and `config.py:69` call `read_text()` on `/sys/class/net/*/{operstate,carrier}` with no `try`. Reading `carrier` on a down/unconfigured interface raises `OSError` on Linux. It propagates out of `resolve_roc_params()` → `_sync_status_from_config()` → `apply_and_reload()` → the `/api/roc/settings` handler → **HTTP 500 with no message** — and also out of the startup path.

Separately, the heuristic itself is weak: it prefers any wired interface with `carrier == 1` without inspecting actual routes.

### 2.6 Unvalidated `int()` in the ROC settings handler and in `from_env`
- `web_ui.py:270`, `web_ui.py:279-283` — `int(data["..."])` on request-supplied values. Non-numeric or empty-string bodies raise `ValueError` → 500. **No port-range validation at all**, so a zone can be saved with port `0` or `99999`.
- `web_ui.py:259-283` — `_handle_allow_connect` raises on bad JSON bodies; `web_ui.py:238-239` swallows some, `:260` and `:266` do not.
- `config.py:182-210` (`from_env`) — bare `int(os.environ.get(...))`. A typo in `bluespin.env` / `secrets.env` kills the service at boot with an unhelpful traceback.
- `config.py:168-180` — `save_persisted_settings` is non-atomic, with no backup; `data_dir=/var/lib/bluespin` may be unwritable → 500 in `_handle_roc_settings`.

### 2.7 `/api/bt/allow_connect` has no UI, doesn't persist, and its name doesn't match behaviour
- `web_ui.py:208` registers the route; **no control exists in the HTML** and no HA entity exists.
- `bluetooth_manager.py:205-206` sets only `status.bt_allow_connect` and never `_config.allow_device_connect` → the setting is silently lost on restart.
- There is no "disable pairing/connect" toggle anywhere in the UI, even though the whole security model depends on it.

### 2.8 Dead code paths
- `bluetooth_manager.py:87`, `:91`, `:326-327` implement an `on_streaming_changed` hook; `app.py:28` constructs `BluetoothManager(config, self.status)` without passing it → dead.
- `AppStatus.extra` (`config.py:250`) is declared and serialized to Home Assistant on every poll, and never populated.
- `web_ui.py:215-216` reaches into private `site._server` for shutdown.

### 2.9 Documentation asserts code that does not exist
| Doc claim | Reality |
|---|---|
| `WALKTHROUGH.md:109` — `aiosendspin` `MediaCommand.SEEK` / `SEEK_RELATIVE` patch is "handled automatically by `deploy_services.py`" | **Zero matches** for `SEEK` / `seek` / `MediaCommand` in `deploy_services.py` (only an unrelated comment at `:349`). A fresh deploy breaks on Music Assistant connect. |
| `GEMINI.md:55` — `deploy_services.py` "Configures community repositories" | Only `rpi_setup.py:61` does that. |
| `GEMINI.md:56` — `deploy_bt_source.py` "Uploads `bt_source/` (excluding `secrets.env`)" | It uploads only `bluespin_pi`, `scripts`, `systemd`, `pyproject.toml` (`:107`, `:115`). |
| `bt_source/deploy/secrets.env.example:2` — `secrets.env` "will NEVER be uploaded to /opt/bluespin" | It **is** uploaded to `~/bluespin-pi/bluespin.env` first (`deploy_bt_source.py:120-121`, `deploy.sh:39`) before the `mv`. |
| `WALKTHROUGH.md:323` — ROC API syncs config "without restarting PipeWire or Sendspin" | `dashboard_server.py:735` runs `rc-service roc-receivers restart`, which **audibly drops the audio stream**. |
| `GEMINI.md:51-62` repo map | Stale: omits `dashboard_server.py`, `deploy_dashboard.py`, and the `bt_source/bluespin_pi` package structure; uses absolute `file:///c:/Users/mwass/...` links that break for anyone else. |

---

## 3. 🟠 Security

The most consequential issue in the project: **two fully unauthenticated control planes bound to `0.0.0.0`.**

### 3.1 Receiver dashboard (`dashboard_server.py`)
`main()` binds `0.0.0.0:80` (line 1609; `deploy_dashboard.py:64` writes `DASHBOARD_HOST="0.0.0.0"`, default port `80` at `:18`). Unauthenticated `POST` handlers:

| Endpoint | Effect | Line |
|---|---|---|
| `/api/action/restart/<svc>` | restarts 7 allowlisted services (kills audio) | `1571-1581` |
| `/api/action/lbu-commit` | writes the Alpine overlay to the SD card | `1582-1588` |
| `/api/roc/config` | rewrites `/etc/roc-receivers.json` + restarts ROC receivers | `1589-1602` |

Good posture today: service names are allowlisted (`ALLOWED_RESTARTS`, line 56) and all output is HTML-escaped via `esc()` (line 1124). Missing: **no token, no session, no CSRF protection, no `Host`/`Origin` validation.** `/api/action/lbu-commit` needs no custom headers, so a plain cross-origin `<form method=post>` from any page the operator visits triggers it (drive-by CSRF). DNS rebinding also defeats "it's only on my LAN."

**Suggested, in priority order:** require a bearer/session token (or bind to `127.0.0.1` and tunnel via Tailscale); validate `Origin`/`Host`; require `Content-Type: application/json` plus a custom header so simple forms are rejected; rate-limit POSTs; log a clear startup line stating the control plane is open.

### 3.2 Source Pi (`bt_source/bluespin_pi/web_ui.py:213`)
Same pattern: `0.0.0.0:8080`, no auth. Destructive POSTs include `POST /api/bt/forget` (wipes every pairing, `:207`) and `POST /api/bt/pair/start` (opens an open pairing window, `:203`). Made worse by `bt_source/scripts/install.sh:69-71`, which sets `DiscoverableTimeout=0`, `PairableTimeout=0`, and `JustWorksRepairing="always"` — silent re-pairing is permanently enabled. The Python pairing-window gate (`bluetooth_manager.py:59`, `:66`) is a good design that the BlueZ config partially undercuts.

### 3.3 Fleet drivers (17 paramiko scripts)
- **`paramiko.AutoAddPolicy()` in all 17 SSH drivers** — no host-key pinning, MITM-able: `deploy_services.py:43`, `deploy_beszel.py:45`, `deploy_dashboard.py:41`, `deploy_bt_source.py:87`, `rpi_setup.py:47`, `cleanup_pi.py:42`, `cleanup_loop_devices.py:42`, `check_status.py:42`, and `:30` in all five `inspect_*.py`, `check_boss_details.py`, `check_archive.py`, `test_boss.py`. Meanwhile `bt_source/deploy/deploy.sh:20-21` uses `StrictHostKeyChecking=accept-new` — two different policies for the same fleet. Recommend `RejectPolicy` + a pinned `known_hosts` (kept local/secret in a public repo).
- **The source-Pi password is echoed to the console on every privileged step.** `deploy_bt_source.py:36` prints `--- Running: {command} ---` and line 126 builds `f"echo '{pi_password}' | sudo -S"`. Also visible in the Pi's `ps` output, and a `'` in the password breaks (or weaponizes) the command. Use key auth, or feed `sudo -S` over the `exec_command` stdin channel. `PI_SSH_KEY` is currently empty in `secrets.env`, so **password auth is the live path**, not the documented key path.
- **Root login with a password everywhere** via `secrets.json` (`PI_USERNAME=root`) → `deploy_services.py:46`, `deploy_beszel.py:48`, `deploy_dashboard.py:49`, `cleanup_pi.py:45`, `cleanup_loop_devices.py:45`, all `inspect_*.py:33`. `deploy_bt_source.py:78` at least defaults to `admin` and supports keys (`:94-97`).
- **Beszel token/key written world-readable:** `deploy_beszel.py:106-123` renders `HUB_URL`/`TOKEN`/`KEY` into `/etc/conf.d/beszel-agent`, written at `:135-136` / `:141-142` with **no `chmod 0600`** — contrast `install.sh:182`, which does. Also `deploy_beszel.py:134` silently overwrites an operator-edited remote config whenever local secrets are non-empty (the "preserve" branch at `:138-139` only fires when they're empty).
- **Shell injection into root heredocs — 14 sites:** `deploy_services.py:80, 114, 128, 231, 258, 287, 320, 367, 379, 386, 472, 491` and `deploy_dashboard.py:65, 92`. Concretely, `deploy_services.py:334` interpolates `command="{sendspin_path}"` where `sendspin_path` came from **the remote host's own `which` output** (`:57`), and re-enters that host as a root heredoc. Same for `lbu add {sendspin_path}` (`:537`) and `lbu add {site_pkgs_path}` (`:558`) — both unquoted and unvalidated. Heredoc bodies are also not scanned for a stray line equal to the `EOF` delimiter, which would truncate the file and execute the remainder as shell. Prefer SFTP writes (`deploy_beszel.py:98-101` already shows the right pattern) plus `shlex.quote()`.
- **Unpinned, unverified downloads:** `deploy_beszel.py:53-56` pipes `releases/latest` straight into `tar -xz -C /usr/bin/` — no version pin, no checksum. `deploy_services.py:52` `apk add` and `install.sh:15-26` `apt-get install -y` are unpinned.
- **Good news:** no bare `except:` and no `subprocess(shell=True)` / `os.system` anywhere in the reviewed scripts. `dashboard_server.py:115-118` uses `subprocess` with list args and timeouts.

---

## 4. 🟡 Structure and duplication

### 4.1 17 copies of the SSH driver boilerplate
There is **no shared module** (`git ls-files` shows no `pi_common.py`, no `lib/`).

| Duplicated block | Count | Representative sites |
|---|---|---|
| `run_ssh_command()` (line-streaming variant, 19-25 lines each) | 9 | `deploy_services.py:20-39`, `deploy_beszel.py:26-41`, `deploy_dashboard.py:21-36`, `rpi_setup.py:21-42`, `check_status.py:20-38`, `cleanup_pi.py:20-38`, `cleanup_loop_devices.py:20-38`, `list_devices.py:20-33`, `deploy_bt_source.py:35-50` |
| `run_ssh_command()` (bulk-read variant, 7 lines, **discards exit status**) | 8 | `check_boss_details.py:20-26`, `check_archive.py:20-26`, all five `inspect_*.py:20-26`, `test_boss.py:20-26` |
| paramiko `ImportError` guard | 16 | `deploy_services.py:5-9` and 15 others |
| `secrets.json` load + 3 module globals | 15 | `deploy_services.py:11-18` and 14 others |
| `SSHClient()` + `AutoAddPolicy` + `connect(timeout=10)` + `finally: close()` | 16 | — |
| `cat << 'EOF' > <path>` upload idiom | 14 | `deploy_services.py` (×12), `deploy_dashboard.py:65, 92` — while `deploy_beszel.py:98-101,124-144` uses SFTP. Two mechanisms for one job. |

Roughly **350 lines are removable** into one `pi_common.py`.

### 4.2 Two secret files with different schemas
Root `secrets.json`: `PI_IP` / `PI_USERNAME` / `PI_PASSWORD` / `BESZEL_HUB_URL` / `BESZEL_TOKEN`. `bt_source/deploy/secrets.env`: `PI_HOST` / `PI_PORT` / `PI_USER` / `PI_SSH_KEY` / `PI_PASSWORD` + all `BLUESPIN_*`. Drift is inevitable. (Good part: `deploy_bt_source.py:82-84` and `deploy.sh:29` correctly filter to `BLUESPIN_*` before shipping env.)

### 4.3 Three deploy entry points, one real implementation
`deploy.ps1` (4 lines, hardcodes `.venv\Scripts\python.exe` with no existence check), `deploy.sh` (41 lines, divergent: `rm -rf ~/bluespin-pi`, bare `sudo` with **no `-S`**, `ssh` without `-t`, no `__pycache__` exclusion, no CRLF→LF normalization), and `deploy_bt_source.py`. Note `bt_source/bluespin_pi/__pycache__/` currently exists on disk and the `scp -r` path would ship it. Keep one entry point.

### 4.4 Runtime config exists only as Python string literals
Six OpenRC scripts and the PipeWire / WirePlumber / ALSA / ROC configs are embedded as heredocs inside `deploy_services.py` and `deploy_dashboard.py`, and `WALKTHROUGH.md:117-200` then restates the same scripts by hand. Move them to a real tree (`receiver/init.d/`, `receiver/conf.d/`, `receiver/pipewire/`), upload verbatim, and have `WALKTHROUGH.md` reference them.

Already-duplicated config: the PipeWire quantum block appears verbatim in `deploy_services.py:86-93` and `install.sh:126-135`. The ROC PipeWire module generator exists twice in two languages — `deploy_services.py:133-230` (roc-**source**, Python-in-heredoc) and `roc_transport.py:23-69` (roc-**sink**).

### 4.5 Magic numbers in five places
The zone/port matrix `10001-10003` (receiver) / `10011-10013` (source) lives in `deploy_services.py:141-156`, `config.py:15-28`, `install.sh:170-179`, `secrets.env.example:14-16`, and implicitly `tests/test_bluespin_roc.py:27-29, 40, 140, 157`. Zone labels are duplicated between `deploy_services.py:67, 76` and `config.py:17, 23`. Hardcoded IPs `192.168.1.17` / `192.168.1.187` appear in `config.py:40, 87, 191`, `ha/bluespin_roc_package.yaml:7, 50-78`, and `web_ui.py:94` — while `WALKTHROUGH.md:326` uses `rasp-03.local`.

### 4.6 Both HTTP servers embed their entire UI in Python strings
`dashboard_server.py:757-1530` (775 lines of HTML+CSS+JS in one string) and `web_ui.py:17-179`. Unmaintainable, untestable, and the two UIs have **duplicated but divergent design languages** (the receiver dashboard has toasts/confirms/responsive grids; the BlueSpin UI has none of that). Extract both to template files and share a stylesheet.

### 4.7 Performance
- `parse_sendspin_log` (`dashboard_server.py:505-507`) reads the **entire** log file on every request and re-scans it twice (`:511-513` and `:559-563`). With 3-second dashboard polling plus the HA sensor, that is constant re-reading of an unbounded file — and on a diskless Alpine Pi `/var/log/*.log` lives on tmpfs with **no rotation anywhere** (`deploy_services.py:298, 338, 484`), so RAM and CPU grow until the Pi OOMs. Read a bounded tail (seek to last N KB) and add logrotate.
- `/api/status` ships ~100 log lines × 2 zones plus 60 × 9 service log lines every 3 s. Move logs to a separate `/api/logs?service=&tail=` endpoint.
- `dashboard_server.py:398` emits `server_time` as naive local time with `%Z` while other timestamps are UTC ISO; the UI renders one raw and one via `toLocaleString()`.

### 4.8 Concurrency
- `_ACTION_LOCK` (`dashboard_server.py:94`) serializes everything: one 20-second service restart (`:1577`) blocks `lbu commit` and `/api/roc/config`.
- `ThreadingHTTPServer` + module-global `_PREV_CPU` / `_PREV_NET` deltas mean **two concurrent dashboard tabs corrupt each other's CPU and throughput figures**.
- `apply_and_reload` (`roc_transport.py:148-167`) restarts the PipeWire client on **every settings save** → audible dropout. The HA zone switch (`ha/bluespin_roc_package.yaml:74-78`) triggers this.

---

## 5. 🟢 User experience

### 5.1 Receiver dashboard — already strong
Present: auto-refresh toggle, pause on hidden tab (`:1216`), under-voltage badge, LBU "N unsaved" button, USB-DAC explanatory banner (`:1327`), log-tab scroll preservation (`:1490-1503`), `confirm()` on destructive actions, toasts, `esc()` everywhere.

Gaps to close:
1. **No ROC controls.** `/api/roc/config` exists (`:1589`) but the ROC grid (`:1384-1397`) is read-only. Add per-zone latency/FEC editing — the endpoint is already there.
2. `apply_roc_config` **silently mutates both zones** when `zone` is absent or unrecognized (`:720` falls back to `["kitchen","deck"]`). Should return 400. It also accepts `fec_code: "ldpc"` (`:726`) which the source can never send (`config.py:37`) — asymmetric validation.
3. **No atomic write / backup** for `/etc/roc-receivers.json` (`:729`). A crash mid-write bricks audio at boot.
4. **No "Save & commit LBU" flow.** The dashboard detects uncommitted files beautifully, but a config change made *from the dashboard itself* isn't auto-flagged and there's no guided "these N files changed — commit?" modal.
5. **Volume is read-only.** `get_mixer_volume` (`:488`) works; there is no set-volume slider or mute toggle — the single most common control anyone reaches for.
6. `get_alsa_playback_state` (`:462-502`) assumes `pcm0p/sub0` (device 0 only) and amixer control names from the hardcoded `ZONES` table.
7. No light theme; `.zones-grid` uses `minmax(420px, 1fr)` (`:937`) which overflows a 375 px phone despite the `@media (max-width: 500px)` fix at `:940`.
8. `detect_service_warning` (`:665-674`) uses fragile substring heuristics (`"INFO" not in recent_logs[-1]`) with no test coverage, and only `beszel` gets warnings.
9. No error surface for the `rc-service roc-receivers restart` failure path in `apply_roc_config`.

### 5.2 Source Pi web UI (`web_ui.py:17-179`) — noticeably rougher
1. **`post()` (`:130-133`) has no error handling at all.** A 500 from `saveRocSettings` produces *zero* feedback — the form just looks like it worked. No toasts, no error banner, no disabled-button-during-request. **This is the biggest UX gap in the project.**
2. **`roc_last_error` is never rendered**, even though it is populated (`roc_transport.py:186`, `:195`) and shipped in `/api/status`. It is exactly the information needed when audio is silent.
3. **No `confirm()` on "Forget All"** (`:70`) — one click destroys every pairing. Destructive POSTs at `:26-27` have no confirmation of any kind.
4. **"Start Pairing (120s)" is a hardcoded label** (`:66`) that ignores `config.pairing_window_s`, and the countdown only updates on the 1.5 s poll so it never ticks smoothly.
5. **Paired devices are an invisible count** (`:62`, `bt_paired_count`). No list, no per-device forget, no last-seen — even though `refresh_state` (`bluetooth_manager.py:285-298`) already collects every device path and alias.
6. `formInitialized` (`:163`) fills the form exactly once, so external changes never reconcile, and there's no "these are the *effective* values (resolved from auto)" indicator.
7. Custom-zone ports appear with defaults 10001-10003 (`:140-142`) regardless of the currently selected zone.
8. No warning that **Apply restarts the ROC sink and drops audio for ~1 s**.
9. No allow-connect toggle despite the endpoint (`:208`).

### 5.3 Home Assistant (`ha/`)
1. **Hardcoded `http://192.168.1.187:8080` and `192.168.1.17`** in 7 places (`bluespin_roc_package.yaml:7, 50-78`) while `WALKTHROUGH.md:326` names the host `rasp-03.local`. Use the mDNS name (Avahi is already deployed, commit `523e6b0`) or a `blue_spin_host` `input_text`/`var`.
2. **`audio_level_pct` and `roc_last_error` are pulled into attributes (`:46`) but shown nowhere** — `ha/dashboard_card.yaml` never references them. A broken ROC link is invisible in HA. Add a `template` binary sensor "BlueSpin ROC Fault" and surface it on the card.
3. **Card is missing entities the package already defines:** `binary_sensor.bluespin_roc_connected` and `sensor.bluespin_roc_target_zone` are absent from `dashboard_card.yaml`.
4. **No ROC latency/FEC controls and no allow-connect control in HA**, even though `rest_command.bluespin_roc_set_zone` (`:74-78`) proves the endpoint works.
5. The zone `select` (`:171-182`) hardcodes a 2-element label→key map; drive it from the API.
6. **`rest:` integration is soft-deprecated** in recent HA in favour of Template entities with `data:`. Worth migrating before it breaks.
7. `rest` sensor `scan_interval: 5` + `timeout: 4` means a downed source Pi retries every 5 s and logs errors forever — add an availability sensor / update coordinator.

### 5.4 Docs
No `README.md` at the root — `WALKTHROUGH.md` is an excellent ops runbook and `GEMINI.md` good agent context, but there is no top-level "what is this, what do I run first". No `LICENSE`. `GEMINI.md:51-62` uses absolute `file:///c:/Users/mwass/...` links — use relative paths.

---

## 6. ✅ Testing and CI

**7 tests, all passing, all in `bt_source/tests/test_bluespin_roc.py` (162 lines).** They are good unit tests for pure functions.

Covered: env→config + `apply_zone_preset` + `save_persisted_settings` (`:21-42`); `resolve_roc_params` ethernet vs Wi-Fi (`:45-60`); `parse_avrcp_volume` (`:63-69`); `render_roc_sink_conf` string assertions (`:72-85`); `compute_rms_percent` (`:88-92`); pairing-window expiry → scan-mode revert (`:95-116`); live aiohttp `/api/status`, `/api/bt/pair/start`, `/api/bt/pair/stop`, `/api/roc/settings` (`:119-162`).

Not covered:
- **`dashboard_server.py` — 1,623 lines, zero tests**, including `apply_roc_config`, all POST handlers, HTML escaping, and every metric parser. Highest-value test target in the repo, and `collect_full_status` is trivially testable by pointing `read_text`/`run_cmd` at fixture strings.
- **`_reconcile_links` (`roc_transport.py:234-294`) — 61 lines of PipeWire graph diffing, entirely untested.** It becomes a pure function over `pw-dump` JSON if refactored to take the dump as an argument. High regression risk, easy to test. Also untested: `_run_cmd` (`:72-86`), `_conf_path` (`:101-104`), `_sync_status_from_config` (`:106`), the stub branch of `apply_and_reload` (`:148-167`), `_restart_roc_proc` (`:172-196`), `_sync_receiver` (`:198-220`), `_watch_loop` (`:296-302`).
- **`bluetooth_manager.py` (335 lines) — ~95% untested:** `_PinlessAgent` (`:46-80`, the BlueZ SSP auth gate and therefore the **security gate**), `start`/`stop` (`:105`, `:132`), `_configure_adapter` (`:148`), real `_set_scan_mode` (`:193`), `set_allow_connect` (`:205`), `_set_device_trusted` (`:208`), `disconnect_current` (`:220`), `reconnect_last` (`:231`), `forget_all` (`:246`), `refresh_state` (`:262`), `_poll_loop` (`:329`). All `dbus-fast` paths are Linux-only and never exercised.
- **`level_monitor.py` (112 lines):** only `compute_rms_percent`; `LevelMonitorService` is never started in the app (bug 2.1), so it is both untested and asymmetric.
- **`config.py:40` `detect_local_ip` and `:50` `detect_outbound_interface` real implementations never run** — always monkeypatched (`tests:48-58`).
- 4 of 9 endpoints unexercised: `/`, `/api/bt/disconnect`, `/api/bt/reconnect`, `/api/bt/forget`, `/api/bt/allow_connect`. Also untested: the `custom`-zone port-validation path (`web_ui.py:277-283`), non-dict / bad-JSON bodies, and `receiver_host`/`receiver_web_port` mutation.
- `__main__.py` (45 lines), `install.sh` (207 lines), `deploy.sh`, `deploy.ps1`, `deploy_bt_source.py` and all 16 root scripts: **zero tests**.
- **The app-level test never launches a real process.** It runs where `pipewire`/`pw-dump` aren't on `PATH`, so `apply_and_reload` takes the **stub branch** (`roc_transport.py:164`, `:167`) — it asserts config state without ever proving a process launched or a link was made.

Infrastructure gaps:
- **No CI at all** — no `.github/`. Add a GitHub Action running `pytest` + `ruff check` + `python -m py_compile`. Cheapest high-value addition in the repo.
- No `[tool.pytest.ini_options]` in `bt_source/pyproject.toml`, no `conftest.py`, no `pytest.ini`/`tox.ini`. Tests depend on a `sys.path` hack (`test_bluespin_roc.py:12`).
- `pytest-asyncio` is declared (`pyproject.toml:24`) but unused — tests hand-roll `asyncio.run` (`:116`, `:162`).
- **No linting/formatting config anywhere** (no `ruff.toml`, no `setup.cfg`, no tool section).
- **No `requirements.txt` or lockfile for the root-level paramiko scripts** (documented only in prose at `WALKTHROUGH.md:74`).
- Flaky-by-design assertions: wall-clock sleeps at `:111` (0.1 s window vs 0.25 s wait) and `:126` `receiver_web_port=1` to "fast-fail" sync (breaks if anything listens on port 1); `web_port=0` at `:124` requires an ephemeral bind.
- **`test_boss.py` at the repo root is a misnamed production script, not a test.** It restarts `sendspin.boss` (`:35`). `pytest` at the root *imports* it, executing `open("secrets.json")` at module level (`:13`) — collection currently yields "no tests collected", but any clean clone without `secrets.json` errors. Rename to `restart_boss.py`.

---

## 7. 🛠 Deploy-script reliability and idempotency

- **Exit codes are captured and never checked in 15 of 16 drivers.** `run_ssh_command` returns the exit status (`deploy_services.py:38-39`, `deploy_beszel.py:40-41`, `deploy_dashboard.py:35-36`, `rpi_setup.py:41-42`, `check_status.py:37-38`, `cleanup_pi.py:37-38`, `cleanup_loop_devices.py:37-38`) and **no caller inspects it**. `deploy_services.py` makes **69 unchecked remote calls**; `deploy_dashboard.py` 15; `deploy_beszel.py` 12. Only `deploy_bt_source.py:136-137` propagates (`raise RuntimeError`).
- **`deploy_services.py:576` prints "Deployment completed successfully!" unconditionally** after those 69 unvalidated commands, ending with `lbu commit -d` at `:564`.
- **8 scripts cannot even see failures** — they discard the exit status entirely: `check_boss_details.py`, `check_archive.py`, all five `inspect_*.py`, `test_boss.py`.
- **Silent fallbacks from remote probe output:** `deploy_services.py:56-57` — if `which sendspin` fails, the guessed `/usr/bin/sendspin` is baked into the init script (`:334`) and `lbu add` (`:537`). `deploy_services.py:554-560` — if the `python3 -c` probe fails, it hardcodes `python3.14` site-packages (`:560`).
- **Swallowed exceptions:** `deploy_services.py:168-169` — a malformed `/etc/roc-receivers.json` reverts to defaults with zero diagnostics (inside the generated `configure-roc-receivers`). `deploy_services.py:519-520` — `/etc/hosts` fix silently skipped. `deploy_bt_source.py:61-63`, `:110-112` — `except OSError: pass` hides real permission/disk failures before an upload. `deploy_beszel.py:130-131` — `except IOError: pass` when reading an existing conf.
- **No command timeouts anywhere.** Only `client.connect(..., timeout=10)` at 16 sites; `exec_command` is unbounded — `deploy_services.py:52` (`apk add`), `:564` (`lbu commit -d`), `deploy_beszel.py:53-55` (`wget | tar` over the network), `deploy_dashboard.py:102`. A hung remote command hangs the driver forever.
- **No dry-run, `--check`, `--verbose`, `--yes`, or rollback flag in any deploy script.** All are unconditional top-to-bottom mutation, and `lbu commit -d` then persists every change to the SD card with no prior snapshot and no restore path.
- **Destructive ops with no confirmation:**
  - `deploy_services.py:51` — `rm -rf /root/.cache/pip && mount -o remount,size=650M /` (undocumented magic 650M).
  - `deploy_services.py:129` — `rm -f /etc/pipewire/usb-sink.conf`.
  - `cleanup_pi.py:84` — `sed -i '/swap/d' /etc/fstab` deletes **any line containing the substring `swap`**, not just swap entries; `:68` `swapoff -a` kills all swaps, not just the ones identified at `:62-63`; `:82` `cp /etc/fstab /etc/fstab.bak` means re-running overwrites the only backup with the already-edited file.
  - `cleanup_loop_devices.py:54, 58` — hardcodes `/dev/loop1` after listing `losetup -a` at `:50` and discarding its output; `:65` unconditionally `rm -rf /media/mmcblk0p1/tmp /media/mmcblk0p1/pip_cache`.
  - `deploy_bt_source.py:103` — `rm -rf {remote_base} && mkdir -p` before uploading: a mid-upload failure leaves a half-deployed tree with the old version already destroyed. No backup of `/etc/bluespin/bluespin.env` before the overwrite at `:132`. `deploy.sh:32` does the identical `rm -rf ~/bluespin-pi`.
- **`install.sh` masks nearly every failure:** `|| true` at `:36, :38, :48, :52, :188, :189, :190, :191, :192` — including the PipeWire/WirePlumber user-service restart at `:192`. Also `:168` `if [ ! -f "${ENV_DIR}/bluespin.env" ]` is dead when invoked from a deploy path (`deploy_bt_source.py:132` / `deploy.sh:41` have already `mv`'d the env there), so it silently depends on caller ordering. `:165-166` re-upgrades pip and reinstalls the app on every run.
- **`deploy.sh:29`** — `grep -E '^BLUESPIN_' ... || true` under `set -euo pipefail` (`:2`): if no `BLUESPIN_` lines match, an **empty** `bluespin.env` is silently deployed.
- **`deploy_dashboard.py:115`** is the only real assertion in the deploy set (`python3 -c '...'` against the dashboard API), but it runs immediately after `rc-service restart` (`:102`) with no sleep/retry, has no exit-code check, and its nested-quote / `d["zones"]` access can raise uncaught. `deploy_services.py:568-574` "verification" runs `rc-service status` + `ps w | grep` and asserts nothing.
- **`rpi_setup.py:52-54`** is the only connect-failure handler in the whole set; every other script lets `SSHException` traceback out.
- **Stale / superseded provisioning:** `rpi_setup.py:61` (enable community repo), `:68` (apk package list), and `:72` (`pip install --break-system-packages sendspin`) overlap `deploy_services.py:52` — two competing provisioning paths, neither documenting the required order. `list_devices.py:42-43` (`apk add portaudio` + `sendspin audio-devices list`) is a leftover from a pre-PipeWire approach that contradicts `deploy_services.py:62-78`.
- **9 scripts added in the initial commit `7d2548f` and never touched since** (`git log --diff-filter=A`): `rpi_setup.py`, `cleanup_pi.py`, `cleanup_loop_devices.py`, `check_status.py`, `check_boss_details.py`, `check_archive.py`, `list_devices.py`, and the five `inspect_*.py`. `inspect_init.py` (46 lines, 3 commands), `inspect_apkovl.py` (46 lines, 3 commands) and `check_archive.py` (47 lines, 4 commands) are pure one-offs. Four are near-identical log/port dumpers: `inspect_running_ports.py:36-48` ≡ `check_boss_details.py:36-43` ≡ `inspect_boot.py:45-60` ≡ `check_status.py:48-68`.
- **Unused locals in all 17 copies:** the `stdin` from `client.exec_command`, and `output_lines` discarded at 12+ call sites (`deploy_services.py:56` uses it; `:568-574` throws all away).
- **Unbounded log dumps to the operator's terminal:** `check_status.py:60, 64, 68`, `inspect_boot.py:58, 60`, `inspect_running_ports.py:44, 48` use bare `cat` on logs that `deploy_services.py:298, 338, 484` configure with no rotation.
- **Build residue on disk (gitignored but shippable via `deploy.sh`):** `__pycache__/` at repo root, `bt_source/bluespin_pi/__pycache__/`, `bt_source/tests/__pycache__/`.

---

## 8. 💡 Expansion ideas

### Audio
1. **Multi-source / per-zone routing on the source Pi** — expose whether `bluez_input.*` links to `roc_sink` per zone instead of one global zone. `_reconcile_links` already models this.
2. **Simultaneous both-zone broadcast** — the receiver already has `zone_kitchen` + `zone_deck`; add a `zones: ["kitchen","deck"]` mode sending one ROC stream to both, with `sess.latency.msec` for alignment.
3. **LDPC FEC** is accepted by the receiver (`dashboard_server.py:726`) but never offered by the source (`config.py:37`). Wire it up and A/B it against `rs8m` on Wi-Fi.
4. **Achieved packet-loss / clock-drain telemetry** from the ROC receivers into the dashboard ROC tiles — today you see *configured* values, not *achieved* ones, which is the number that matters.
5. **Per-zone volume control** from the dashboard (`amixer -c N sset` is the inverse of the existing `sget`).
6. **Sendspin + Bluetooth mixing policy** — duck/duck-restore when A2DP starts over a Sendspin stream. The unused `on_streaming_changed` hook (`bluetooth_manager.py:87`) is the natural seam.

### Operations
7. **A real `bluespin doctor` CLI** replacing the 13 one-off scripts with subcommands (`doctor bt`, `doctor roc`, `doctor lbu`, `doctor alsa`, `doctor ports`).
8. **Log rotation on the Pi** — `/var/log/*.log` are unbounded tmpfs files that will eventually OOM a Pi 3B.
9. **Atomic config writes + `lbu` snapshots** — write to `.tmp` + `os.replace`, and retain the previous `apkovl.tar.gz` so a bad deploy is revertible.
10. **Deploy `--dry-run` plus a post-deploy assertion mode.** Making `run_ssh_command` raise on non-zero exit (only `deploy_bt_source.py:136` does this) is a one-function change with a large reliability payoff.
11. **Pin versions + checksums** for `beszel-agent` and `sendspin`; record installed versions in the repo.
12. **Ansible, or a `pyproject`-based `pi_cli.py`**, as the eventual replacement for 17 paramiko scripts.

### Home Assistant
13. **A proper config-flow integration** (`bluespin/` custom component) instead of 187 lines of YAML — device registry entries, real diagnostics, no hardcoded IP.
14. **Auto-discovery via mDNS `_bluespin._tcp`** (or MQTT) so HA finds new source Pis with zero configuration.
15. **Automations shipped with the package** — close the pairing window automatically when a device connects; alert on `roc_last_error`; notify on under-voltage.

### Features
16. **OLED display** — config (`config.py:102-105`) and deps (`pyproject.toml:17-21`) already exist with **zero implementation**. Either build it (name, IP, codec, level meter, pairing countdown — genuinely useful on a speaker) or delete the dead config surface.
17. **Multi-source support** — several BT source Pis with a receiver-side source picker.
18. **Tailscale / WireGuard-aware dashboard links** so remote access doesn't mean exposing port 80.

---

## 9. Priority punch list

### P0 — do first
1. Wire `await self.level_monitor.start()` into `app.py` `start()` (bug 2.1)
2. Add a token / CSRF guard to `dashboard_server.py` and `web_ui.py` POSTs, or bind both to localhost (security 3.1, 3.2)
3. Fix `WALKTHROUGH.md:109` or actually implement the `MediaCommand.SEEK` patch (bug 2.9)
4. Stop echoing the Pi password in `deploy_bt_source.py:36` and `:126` (security 3.3)
5. Guard the I/O in `detect_outbound_interface` and every `int()` in `web_ui.py` / `config.py:from_env` (bugs 2.5, 2.6)
6. Restart the ROC sink when `_proc.returncode is not None` in `_watch_loop` (bug 2.4)

### P1
7. Extract `pi_common.py` — one SSH driver, host-key pinning, exit-code checking (kills ~350 lines; fixes most of §7)
8. Surface `roc_last_error` in both web UIs and in HA; add error/toast handling to `web_ui.py`
9. Reconcile the latency numbers (`config.py:128` vs `web_ui.py:99` vs `config.py:243`) and pass latency into `render_roc_sink_conf`
10. Extract `HTML_PAGE` from both servers into template files; move embedded Pi configs into a real `receiver/` tree
11. Add CI (pytest + ruff + `py_compile`) and a ruff config; add a lockfile for root deps
12. Rename `test_boss.py` → `restart_boss.py` so root `pytest` is safe
13. Bounded log tailing in `dashboard_server.py` + logrotate on the Pi
14. Make all config writes atomic (`os.replace`) with a backup

### P2
15. Delete `deploy.ps1` and `deploy.sh`, or make them thin wrappers of `deploy_bt_source.py`
16. Single secrets schema; mDNS hostnames everywhere; one source of truth for the zone/port matrix
17. ROC controls in the receiver dashboard; paired-device list with per-device forget; volume sliders
18. HA: availability/fault sensors, remove hardcoded IPs, migrate `rest:` → template `data:`
19. `bluespin doctor` CLI to retire the 13 `inspect_*`/`check_*` scripts
20. Root `README.md` + `LICENSE`; fix `GEMINI.md` absolute links and stale repo map

### P3
21. HA custom component with mDNS auto-discovery
22. Both-zone broadcast, LDPC FEC, achieved-ROC telemetry, mixing policy via `on_streaming_changed`
23. Build or remove the OLED subsystem

---

## 10. Suggested review order for the next agent

1. `bt_source/bluespin_pi/app.py` — bugs 2.1, 2.8 (start wiring, dead callback)
2. `bt_source/bluespin_pi/config.py` — bugs 2.2, 2.5, 2.6 (latency, I/O, `int()`)
3. `bt_source/bluespin_pi/roc_transport.py` — bugs 2.3, 2.4 (latency not applied, no crash recovery)
4. `bt_source/bluespin_pi/web_ui.py` — bugs 2.6, 2.7 and UX §5.2
5. `dashboard_server.py` — security §3.1, perf §4.7, UX §5.1, `apply_roc_config` at `:713-740`
6. `deploy_services.py` + `deploy_bt_source.py` + `deploy_beszel.py` — §3.3 and all of §7
7. `bt_source/tests/test_bluespin_roc.py` — extension targets in §6
8. `WALKTHROUGH.md` / `GEMINI.md` — doc-vs-code table in §2.9

---

## 11. Remediation status (2026-11-29, `feature/review-remediation`)

Everything in §9 P0/P1/P2 was addressed except GUI authentication (deliberately
out of scope: trusted internal LAN only), which is still open. Notable items:

- `pi_common.py` + `doctor.py` replaced the 13 one-off scripts; every driver now
  fails on non-zero exit, pins host keys (TOFU) and normalises line endings.
- `dashboard_server.py`: bounded log tails, `/api/logs`, atomic ROC writes with
  rollback, no-op detection (an unchanged apply restarts nothing), per-zone
  volume/mute, per-zone ROC latency/FEC, drag/focus-safe re-renders, light
  theme, JSON 400/500 handling, single-flight status cache.
- `bt_source/`: `level_monitor` actually started, `on_streaming_changed` wired,
  sink crash recovery with backoff, drained stderr pipe, correct channel
  layouts, atomic `settings.json`, validation on every POST, template moved to
  `bluespin_pi/templates/dashboard.html`.
- Deploy tooling: syntax gate + health check + rollback for the dashboard,
  a 15-minute log cap on the receiver, `TMPDIR=/dev/shm` for `lbu commit`.
- Tooling/docs: CI workflow, root `README.md`/`LICENSE`, HA package rewritten
  around `!secret` + templated URLs with fault/level entities, `GEMINI.md`
  links fixed, `WALKTHROUGH.md` SEEK claim corrected (the installed
  aiosendspin already has SEEK; nothing patched site-packages).

Three defects were found only on the hardware during the remediation deploy:

1. A killed roc-sink client can leave its `roc_sink` PipeWire node behind.
   Links are made by node name, so audio would be routed into the dead node
   while every status field looked healthy. Now the pre-start sweep destroys
   leftovers and the reconciler kills any duplicate (keeping the newest).
2. `node.latency` was set to the full ROC latency in the source's PipeWire
   config, which would buffer that delay a second time on top of the receiver's
   `sess.latency.target`. The override is gone; the receiver owns the latency.
3. The audio-level meter read 0% while music played: `pw-record --target
   roc_sink` captures a sink's monitor only with `stream.capture.sink=true`,
   and the linear RMS scale mapped a real (quiet) A2DP feed to ~0%. Both fixed
   and verified live (0-43% movement on actual music).

Also fixed after the listening test: `_reconcile_links` linked to
`roc_sink:input_FL`, but the module's input ports are named `send_FL`/`send_FR`.
It worked only because WirePlumber auto-links the default sink; the fallback now
discovers the real port names from `pw-dump`.

Still open after this pass: GUI authentication (by decision) and the P3 feature
ideas (both-zone broadcast, LDPC, achieved-packet-loss telemetry, HA custom
component).
