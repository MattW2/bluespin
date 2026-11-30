# Restructure Plan — BlueSpin / Raspberry Pi Sendspin

**Status:** all phases landed; hardware-only smoke checks remain
**Created:** 2026-11-29
**Decisions:** adopt **BlueSpin** as the umbrella name; sibling top-level
directories; host CLI as a package with thin root wrappers; rename `bt_source/`
→ `source/`; delete `GEMINI.md` in favour of `AGENTS.md`; archive the deprecated
HA YAML package under `docs/archive/`.

## 1. Why restructure

The repository grew from "one receiver repo with helper scripts" into four
deployables that share a name but not a layout:

- the Alpine receiver runtime (`dashboard_server.py`) sits at the root,
- the receiver's boot configuration exists only as heredocs inside
  `deploy_services.py` and `deploy_dashboard.py`,
- the Debian source is the only real package (`bt_source/`), isolated by a name
  that predates the BlueSpin identity,
- host-side SSH/deploy/diagnostic code is mixed in at the root,
- the Home Assistant integration is at the root (correct, HACS requires it) but
  its documentation lives under `ha/`, next to a deprecated YAML package,
- five documents overlap and drift (`README`, `WALKTHROUGH`, `GEMINI`,
  `CODE_REVIEW`, two package READMEs), and the zone/port matrix is copied in
  six places.

The goal is not a rewrite. It is to give each concern one obvious home, make
the receiver's Pi configuration reviewable as files, and make the documentation
match the code.

## 2. Goals and non-goals

**Goals**

1. One directory per deployable, mirroring where the code actually runs.
2. Receiver boot configuration in real files, uploaded verbatim, referenced by
   the runbook instead of duplicated in it.
3. A single source of truth for zones/ports.
4. Host commands discoverable through one CLI, without breaking current usage
   during the transition.
5. Docs that a new contributor or agent can trust: `AGENTS.md` canonical,
   `README.md` a front door, `WALKTHROUGH.md` a runbook.
6. No behaviour change on either Pi.

**Non-goals (this pass)**

- Rewriting the dashboard UI or splitting `dashboard_server.py` into a package.
- Adding authentication to either control plane.
- Changing the HA integration domain, entity ids, package name, or service
  names (breaking changes for existing installs).
- Hardware changes or new features.

## 3. Naming

Current names in use:

| Place | Name |
| --- | --- |
| Local folder | `RaspberryPi Sendspin` |
| GitHub repo | `MattW2/bluespin` |
| README title | `Raspberry Pi Sendspin` |
| Product / HA integration | `BlueSpin ROC` / domain `bluespin` |
| Source package + CLI | `bluespin_pi` / `bluespin-pi` |

**Recommendation: adopt `BlueSpin` as the umbrella name and stop using two.**
It is already the integration name, the repo name, the package prefix and the
card name. Only the README title and the local folder are inconsistent; no code
has to change, and existing HACS/entity URLs keep working.

Suggested identity:

> **BlueSpin** — Bluetooth, ROC and Sendspin multi-room audio for Raspberry Pi.

Alternatives considered:

| Name | Fit | Cost |
| --- | --- | --- |
| **BlueSpin** (recommended) | Already everywhere; short; matches the icon | Rename local folder + README title only |
| `Sendspin Bridge` | Describes source→receiver forwarding | GitHub rename, HACS custom-repo URL update, docs rewrite; "Sendspin" is upstream tech, risks implying an official component |
| `PiSound Mesh` / `PiAudio Mesh` | Describes multi-room | Generic, collision-prone, no existing code uses it |
| Keep both names | No decision needed | Permanent confusion in issues, logs and docs |

If a different umbrella name is chosen, do it **before Phase 5** so docs are
written once. A GitHub rename is cheap for a single-user project (GitHub
redirects the old URL, but the HACS custom-repository URL and local clone must be
updated). Do **not** rename `custom_components/bluespin`, the `bluespin` domain,
`bluespin_pi`, `bluespin-pi`, `bluespin.service`, or existing entity ids.

## 4. Target layout

```
assets/                          # icons and future branding
custom_components/bluespin/      # HACS-mandated location; content unchanged
receiver/                        # everything the Alpine receiver runs
  dashboard_server.py
  templates/dashboard.html       # extracted from HTML_PAGE
  system/                        # real files, no heredocs
    alsa/asound.conf
    conf.d/{sendspin.boss,sendspin.usb,pi-dashboard}
    crond/cap-audio-logs
    init.d/{sendspin,pipewire-system,wireplumber-system,roc-receivers,monitor-usb-dac,pi-dashboard}
    pipewire/10-headless-zones.conf
    wireplumber/50-headless.conf
    usr/bin/{configure-roc-receivers,monitor-usb-dac}
source/                          # renamed from bt_source/
  bluespin_pi/                   # package name unchanged
  deploy/{secrets.env.example,deploy.sh,deploy.ps1}
  scripts/install.sh
  systemd/bluespin.service
  README.md
  pyproject.toml
fleet/                           # host-side package (Windows/Linux)
  __init__.py  __main__.py       # python -m fleet ...
  pi.py                          # SSH/SFTP/secrets (from pi_common.py)
  zones.py                       # loads/validates zones.toml
  doctor.py                      # from doctor.py
  deploy/{receiver,dashboard,source,beszel}.py
tests/
  receiver/  source/  fleet/  integration/
docs/
  WALKTHROUGH.md                 # moved from root
  home-assistant.md              # moved from ha/README.md
  CODE_REVIEW.md                 # moved from root, marked historical
  RESTRUCTURE_PLAN.md            # this file
  archive/ha-yaml-package/       # deprecated package + a README explaining why
  plans/multi-device.md          # moved from ha/MULTI_DEVICE_PLAN.md
zones.toml                       # single source for zone names/ports/labels
AGENTS.md
README.md
LICENSE
pyproject.toml (optional)        # dev tooling metadata; keep requirements.txt if simpler
pytest.ini  ruff.toml  requirements.txt
.github/workflows/ci.yml
```

Root-level compatibility wrappers during the transition: `doctor.py`,
`deploy_services.py`, `deploy_dashboard.py`, `deploy_bt_source.py`,
`deploy_beszel.py`, each a few lines delegating to `fleet`. Keep them until the
new CLI has been used for one full deploy cycle, then decide whether to keep
them as documented aliases or remove them.

## 5. File mapping

| Today | Target | Notes |
| --- | --- | --- |
| `dashboard_server.py` | `receiver/dashboard_server.py` | Still deployed as `/usr/bin/pi-dashboard`; template shipped separately |
| `HTML_PAGE` in `dashboard_server.py` | `receiver/templates/dashboard.html` | Uploaded to `/usr/share/pi-dashboard/dashboard.html`; server reads it with a clear startup error if missing |
| `deploy_services.py` heredocs | `receiver/system/**` | Uploaded with `pc.upload_file`/`upload_text`, not shell heredocs |
| `deploy_dashboard.py` init script | `receiver/system/init.d/pi-dashboard` + `conf.d/pi-dashboard` | |
| `deploy_services.py` | `fleet/deploy/receiver.py` | Thin orchestration over `receiver/system/**` |
| `deploy_dashboard.py` | `fleet/deploy/dashboard.py` | Keeps syntax gate, health check, rollback, log cap |
| `deploy_beszel.py` | `fleet/deploy/beszel.py` | |
| `deploy_bt_source.py` | `fleet/deploy/source.py` | |
| `doctor.py` | `fleet/doctor.py` | Subcommands unchanged |
| `pi_common.py` | `fleet/pi.py` | Same public functions, import path changes |
| `bt_source/` | `source/` | `git mv`; package/CLI names unchanged |
| `tests/*` | `tests/receiver`, `tests/fleet`, `tests/integration` | Imports switch to `receiver.dashboard_server` or `pythonpath` stays explicit |
| `bt_source/tests/` | `tests/source/` | Source pyproject `testpaths` updated |
| `ha/README.md` | `docs/home-assistant.md` | Relative links fixed |
| `ha/bluespin_roc_package.yaml`, `ha/dashboard_card.yaml` | `docs/archive/ha-yaml-package/` | Deprecated; archive with a warning, do not extend |
| `ha/MULTI_DEVICE_PLAN.md` | `docs/plans/multi-device.md` | Historical |
| `WALKTHROUGH.md`, `CODE_REVIEW.md` | `docs/` | Links updated; CODE_REVIEW gets a "historical" banner |
| `GEMINI.md` | deleted | Content absorbed into `AGENTS.md` |

## 6. Phases

Each phase is a separate commit (ideally a PR) and leaves the repo green.

### Phase 0 — Baseline

- Run both test suites and ruff; record the commands and results.
- Confirm `git status` clean and note the starting commit.
- **Acceptance:** baseline recorded in the phase commit message.

### Phase 1 — Extract `fleet/` — **landed**

- [x] `git mv pi_common.py fleet/pi.py`, `git mv doctor.py fleet/doctor.py`,
      `git mv deploy_*.py fleet/deploy/`.
- [x] Add `fleet/__init__.py`, `fleet/__main__.py` with `doctor` and
      `deploy {receiver,dashboard,source,beszel}` subcommands.
- [x] Replace root scripts with thin wrappers that call `fleet` entry points.
- [x] Update imports, `ROOT_DIR` path calculations, ruff config, and CI.
- [x] Rewrite the Beszel driver on `fleet.pi` (host-key pinning, 0600 config,
      exit-code checks, `TMPDIR=/dev/shm lbu commit`).
- **Acceptance:** `python -m fleet --help` and the wrappers' `--help` work;
  root pytest (65 tests) and ruff pass. Live `doctor`/`deploy --dry-run` checks
  remain for the next hardware session because they need the secrets file and
  SSH access.

### Phase 2 — Receiver files and template — **landed**

- [x] Move the dashboard to `receiver/dashboard_server.py` and extract the
      HTML/CSS/JS to `receiver/templates/dashboard.html`.
- [x] Move every receiver OpenRC/PipeWire/WirePlumber/ALSA/cron/helper-script
      heredoc into `receiver/system/` (including the dashboard init script,
      log cap and Beszel init script).
- [x] Keep one placeholder (`@@SENDSPIN_PATH@@`) in the Sendspin init script;
      the renderer refuses to upload any unresolved token.
- [x] Upload every payload with `pc.upload_text` (explicit mode), never a shell
      heredoc.
- [x] Ship the template to `/usr/share/pi-dashboard/dashboard.html`, check it is
      readable, and add `/usr/share/pi-dashboard` to the LBU list.
- [x] Add tests for the payload tree, placeholder rendering and template loader.
- **Acceptance:** every extracted file matches the string previously written by
  the deployer (verified against `HEAD` with an AST comparison); 75 tests and
  ruff pass. `deploy dashboard --check-only` and the live ROC/audio smoke test
  remain for the next hardware session.

### Phase 3 — Rename `bt_source/` → `source/` — **landed**

- [x] Move the package, tests, deploy wrappers, scripts, systemd unit and
      README with `git mv`.
- [x] Update `fleet/pi.py` (`SOURCE_ENV`), `fleet/deploy/source.py`, CI
      `working-directory`, `pytest.ini`, `.gitignore`, docs and HA references.
- [x] Keep `/opt/bluespin`, `/etc/bluespin`, `bluespin_pi`, `bluespin-pi` and
      the root `deploy_bt_source.py` wrapper name unchanged.
- **Acceptance:** root pytest (93 tests) and ruff pass; `cd source && pytest`
      passes. A live `--check-only` deploy remains for the next hardware
      session.

### Phase 4 — One zone matrix — **landed**

- [x] Add `zones.toml` with zone ids, receiver ids, labels, services, ALSA
      cards, Sendspin ports, settings dirs, ROC ports and ROC defaults.
- [x] `fleet/zones.py` loads and validates it (unique ids/services/ports, port
      ranges, valid FEC).
- [x] Receiver deploy renders `/etc/conf.d/sendspin.*` and
      `/etc/pi-dashboard-zones.json`; the dashboard loads that file with a
      built-in fallback.
- [x] Source deploy publishes `BLUESPIN_ZONE_PRESETS`; `bluespin_pi.config`
      parses it and falls back to the built-in presets.
- [x] Consistency tests compare `zones.toml` with the dashboard fallback, source
      presets, `configure-roc-receivers` defaults and the rendered Sendspin
      configs.
- **Note:** `/etc/roc-receivers.json` remains runtime state. A deploy does not
  overwrite tuned latency/FEC; only the defaults generated on a fresh install
  come from `zones.toml`.
- **Acceptance:** changing a port in `zones.toml` reaches both deploy paths;
  93 tests and ruff pass.

### Phase 5 — Documentation — **landed**

- [x] Rewrite `README.md`: identity, topology, roles, quick start, repo map,
      HA, documentation index, design notes and tests.
- [x] Keep `AGENTS.md` canonical and point it at the new paths and docs.
- [x] Move/dedupe the runbook to `docs/WALKTHROUGH.md`; it now links to
      `receiver/system/**`, `zones.toml` and the HA guide instead of restating
      the service files.
- [x] Move the HA guide to `docs/home-assistant.md`; archive the YAML package
      under `docs/archive/ha-yaml-package/`; move the multi-device plan to
      `docs/plans/`.
- [x] Add historical banners to `docs/CODE_REVIEW.md` and the archived plan.
- **Acceptance:** the Markdown link test (`tests/test_docs.py`) passes, no
  relative links point at missing files, and no live document uses
  `file:///` links.

### Phase 6 — CI and cleanup — **landed**

- [x] Split CI into receiver+fleet, integration and source jobs with explicit
      paths; keep `py_compile`/`compileall`.
- [x] Add `tests/test_docs.py` as the Markdown link/path check and keep the
      `zones.toml` consistency tests.
- [x] Keep the root `doctor.py` / `deploy_*.py` wrappers as documented
      supported aliases.
- [x] Delete local caches (`__pycache__`, `.pytest_cache`, `.ruff_cache`) and
      the empty `ha/` directory.
- **Acceptance:** tests and ruff are green; `git grep` finds `bt_source` only in
      the historical review/plan, the wrapper name and phase history.

## 7. Verification checklist

- [ ] `python -m pytest` at the root passes (receiver, fleet, integration).
- [ ] `cd source && python -m pytest` passes.
- [ ] `ruff check .` in both trees passes.
- [ ] `python -m fleet --help`, `doctor --help`, and every legacy wrapper work.
- [ ] `deploy_bt_source.py --check-only` and `deploy_dashboard.py --check-only`
      pass against both Pis.
- [ ] Receiver: dashboard health, both zones play, ROC no-op save restarts
      nothing, changed save restarts only ROC.
- [ ] Source: service active, pairing window opens/closes, phone audio reaches
      the selected zone.
- [ ] HA: existing config entry still loads; no duplicate entities from the
      archived YAML package.
- [ ] `lbu list` shows the expected new files; `lbu commit -d` succeeds.
- [ ] `git grep -n "bt_source/\|GEMINI\|ha/bluespin_roc_package"` returns only
      intentional historical/archive hits.

## 8. Risks and mitigations

| Risk | Impact | Mitigation |
| --- | --- | --- |
| HACS path moved by accident | Integration disappears from installs | Never move `custom_components/bluespin/`; CI asserts the path exists |
| Deploy path drift | A deploy writes the wrong file or misses `lbu add` | Upload from `receiver/system/**` with explicit destination map; dry-run diff; Pi smoke test |
| Import breakage from moving modules | Tests/CLI fail mid-migration | One phase per commit; wrappers; run both suites each phase |
| Source rename missed in docs/CI | Broken commands | `git grep` checklist; deploy `--check-only` |
| Diskless receiver loses changes | Boot regression | `lbu add` for every new path; commit from `/dev/shm`; reboot test on hardware |
| Docs drift again | Future confusion | AGENTS rule: same-change doc updates; CI link/path check; single-source facts |
| Losing the old layout's muscle memory | Friction | Root wrappers kept until the new CLI is routine |

## 9. Open items

1. **Naming:** resolved — `BlueSpin`.
2. **Root wrappers:** kept as supported aliases for now; revisit after one full
   deploy cycle on the new CLI.
3. **Deprecated HA YAML package:** resolved — archive under `docs/archive/`.
4. **Dashboard template delivery:** resolved — the dashboard reads
   `/usr/share/pi-dashboard/dashboard.html`, with a repo-relative fallback for
   tests and local runs.
5. **`zones.toml` scope:** resolved for receiver config, the dashboard payload,
   source presets and the consistency tests. HA still reads the live zone list
   from the source API, so it needs no generated file.

## 10. Execution log

| Date | Change |
| --- | --- |
| 2026-11-29 | Added `assets/icon.png` + `assets/bluespin-icon.png`; README header; commit `88ffc1f`. |
| 2026-11-29 | Wrote `AGENTS.md`, refreshed `README.md`, added this plan, removed `GEMINI.md`; commit `44d0cd3`. |
| 2026-11-29 | Phase 1: `fleet/` package + `python -m fleet` CLI, root wrappers, modernised Beszel driver, CI/ruff updates. |
| 2026-11-29 | Phase 2: `receiver/` dashboard + template, `receiver/system/` payload tree, file-upload deployers, receiver payload tests. |
| 2026-11-29 | Phase 3: `bt_source/` renamed to `source/`; paths, CI, pytest, secrets and docs updated. |
| 2026-11-29 | Phase 4: `zones.toml` + `fleet/zones.py`; receiver config/dashboard and source presets rendered; consistency tests added. |
| 2026-11-29 | Phase 5: docs moved to `docs/`, runbook deduped, HA YAML archived, historical banners added. |
| 2026-11-29 | Phase 6: CI split into three jobs, Markdown link test added, wrappers kept as aliases, caches removed. |
| 2026-11-30 | Added `--env-file` to `fleet deploy source` and `fleet doctor source-*` for per-Pi secrets, with tests and docs. |
