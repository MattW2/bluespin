# Archived Home Assistant YAML package

These files are the pre-integration, single-device Home Assistant setup:

- `bluespin_roc_package.yaml` — REST/template package with hardcoded entity ids
- `dashboard_card.yaml` — Lovelace `entities` card for that package

They are **archived for history only**. Do not install them alongside the
[BlueSpin ROC integration](../../home-assistant.md); doing so creates duplicate
entities. The supported path is the HACS integration in
`custom_components/bluespin/`.
