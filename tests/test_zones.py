"""Cross-check zones.toml against every place that consumes the zone matrix."""

from __future__ import annotations

import importlib.util
import json
from importlib.machinery import SourceFileLoader
from pathlib import Path

import dashboard_server as ds
import pytest
from bluespin_pi import config as source_config

from fleet.deploy import receiver, source
from fleet.zones import ZoneError, dashboard_payload, load_zones, roc_defaults, source_presets

ROOT = Path(__file__).resolve().parents[1]
CONFIGURE_SCRIPT = ROOT / "receiver" / "system" / "usr" / "bin" / "configure-roc-receivers"


def test_zone_file_loads_the_two_zones() -> None:
    zones = load_zones()
    assert [zone.id for zone in zones] == ["kitchen", "deck"]
    assert [zone.receiver_id for zone in zones] == ["boss", "usb"]
    assert [zone.service for zone in zones] == ["sendspin.boss", "sendspin.usb"]


def test_dashboard_defaults_match_zones() -> None:
    assert dashboard_payload(load_zones()) == ds.DEFAULT_ZONES


def test_source_defaults_match_zones() -> None:
    assert source_presets(load_zones()) == source_config.DEFAULT_ZONE_PRESETS


def test_dashboard_loads_the_generated_zone_payload(monkeypatch) -> None:
    payload = dashboard_payload(load_zones())
    monkeypatch.setenv("DASHBOARD_ZONES", json.dumps(payload))
    assert ds._load_dashboard_zones() == payload
    assert ds.ROC_ZONES == ("kitchen", "deck")


def test_configure_roc_defaults_match_zones() -> None:
    loader = SourceFileLoader("configure_roc_receivers", str(CONFIGURE_SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    assert roc_defaults(load_zones()) == module.DEFAULT_CFG


def test_sendspin_conf_is_rendered_from_the_zone() -> None:
    kitchen = load_zones()[0]
    rendered = receiver.render_sendspin_conf(kitchen)
    assert 'SENDSPIN_NAME="Kitchen Media Pi"' in rendered
    assert '--audio-device zone_kitchen' in rendered
    assert "--port 8927" in rendered
    assert "--settings-dir /etc/sendspin/boss" in rendered
    assert "@@" not in rendered


def test_source_parser_accepts_the_generated_presets() -> None:
    presets = source_presets(load_zones())
    assert source_config.parse_zone_presets(json.dumps(presets)) == presets


def test_source_deploy_env_contains_zone_presets() -> None:
    zones = load_zones()
    env = source.build_bluespin_env(
        {"bluespin_env": {"BLUESPIN_NAME": "BlueSpin Test"}}, zones
    )
    assert env["BLUESPIN_NAME"] == "BlueSpin Test"
    assert env["BLUESPIN_TARGET_ZONE"] == "kitchen"
    assert json.loads(env["BLUESPIN_ZONE_PRESETS"]) == source_presets(zones)


def test_roc_merge_preserves_tuned_latency_and_fec() -> None:
    zones = load_zones()
    existing = {
        "kitchen": {
            "source_port": 1,
            "repair_port": 2,
            "control_port": 3,
            "latency_ms": 40,
            "fec_code": "disable",
            "target_node": "alsa_output.old",
            "note": "keep me",
        }
    }
    merged = receiver.merge_roc_config(existing, zones)
    kitchen = merged["kitchen"]
    assert kitchen["source_port"] == 10001
    assert kitchen["repair_port"] == 10002
    assert kitchen["control_port"] == 10003
    assert kitchen["target_node"] == "alsa_output.boss"
    assert kitchen["latency_ms"] == 40
    assert kitchen["fec_code"] == "disable"
    assert kitchen["note"] == "keep me"
    assert merged["deck"] == roc_defaults(zones)["deck"]


def test_upload_zone_configs_writes_conf_and_dashboard_json(monkeypatch) -> None:
    calls = []

    def fake_upload(client, content, remote_path, *, mode=0o644, label=""):
        calls.append((remote_path, content))

    monkeypatch.setattr(receiver.pc, "upload_text", fake_upload)
    receiver.upload_zone_configs(None, load_zones())

    targets = dict(calls)
    assert "/etc/conf.d/sendspin.boss" in targets
    assert "/etc/conf.d/sendspin.usb" in targets
    payload = json.loads(targets["/etc/pi-dashboard-zones.json"])
    assert [zone["id"] for zone in payload] == ["boss", "usb"]
    assert payload == dashboard_payload(load_zones())


def test_source_parser_rejects_bad_ports() -> None:
    assert source_config.parse_zone_presets('{"attic": {"source_port": 0}}') == {}


def test_duplicate_ports_are_rejected(tmp_path: Path) -> None:
    raw = (ROOT / "zones.toml").read_text(encoding="utf-8")
    broken = raw.replace("source_port = 10011", "source_port = 10001")
    path = tmp_path / "zones.toml"
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(ZoneError, match="Port 10001"):
        load_zones(path)
